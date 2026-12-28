#! /usr/bin/env python
# -*- coding: utf-8 -*-
# vim:fenc=utf-8
#
# Copyright © 2016 Binux <roy@binux.me>

import json
import re
import warnings
from typing import Optional

import aiosqlite
from jinja2.nodes import Filter, Name
from sqlalchemy import update

import config
from db import DB, Site, Task, Tpl, User
from db.basedb import engine
from db.user_oidc import UserOidc
from libs import mcrypto as crypto
from libs.fetcher import Fetcher
from libs.log import Log

logger_db_converter = Log("QD.DB.Converter").getlogger()


class OidcTableError(RuntimeError):
    """OIDC 绑定表不可用时抛出, 用于阻断服务启动而不是静默降级。"""


async def ensure_user_oidc_table():
    """幂等创建 OIDC 账号绑定表; 失败时抛出 OidcTableError。

    并发首次启动的竞态（PR #643 第三轮评审第 3 条）：`create_all(checkfirst=True)`
    生成的是不带 `IF NOT EXISTS` 的 `CREATE TABLE`，checkfirst 与真正的 CREATE
    之间存在窗口——两个实例几乎同时走到这里时，后一个拿到「表已存在」，
    随后被下面的 `raise OidcTableError` 终止启动。故建表改用
    `CreateTable(..., if_not_exists=True)`，由数据库保证幂等，窗口消失。

    索引不能用同样的写法一刀切，这一点实测确认过（不是推断）：
    `CreateIndex(..., if_not_exists=True)` 在 **MariaDB 11.8 与 SQLite 上可用**，
    在 **MySQL 8.0 上是语法错误（ERROR 1064）**，照搬会让 MySQL 部署每次启动
    都失败。因此按方言能力分流：支持的方言用 `IF NOT EXISTS`，其余先查
    `inspect` 再建，避免依赖错误码。

    另一处与评审建议不同、同样有实测依据：**`create_all(checkfirst=True)` 不会
    为已存在的表补建索引**（SQLAlchemy 1.4 的 SchemaGenerator 在 checkfirst 命中
    时整表跳过，连索引一起跳过；实测表存在时索引数恒为 0）。所以索引必须
    单独建，不能靠 create_all 兜底。

    索引失败一律降级为 warning 而不 raise：唯一约束 `uq_user_oidc_provider_subject`
    内联在 `CREATE TABLE` 里，表建好即具备正确性保证；三个单列索引只影响查询
    性能，为它们拒绝启动得不偿失。

    字符集以模型声明为准: `UserOidc.__table__` 的 `__table_args__` 已声明
    `mysql_charset='utf8mb4'` (db/user_oidc.py), 编译出的 DDL 自带 `CHARSET=utf8mb4`。
    这里**不**向 create_all 传 `mysql_charset=` —— 该关键字不属于
    `MetaData.create_all()` / `Table.create()` 的签名 (会 TypeError:
    "MetaData.create_all() got an unexpected keyword argument 'mysql_charset'"),
    表级字符集的唯一权威来源是模型上的 dialect option。若两者都需要变更,
    改模型而不是调用点, 以免出现两处声明不一致。

    建表失败必须可见: 调用点 run.py:62 是 `loop.run_until_complete(run)`, 异常会
    直接从 `convert_new_type()` 冒泡、终止 start_server() (实测进程 exit 1,
    不会启动 HTTP 服务)。若不抛而只记日志, 服务会照常起来, 运行期 OIDC 请求
    才以 `1146 Table '...user_oidc' doesn't exist` 失败。
    """

    def _create(sync_conn):
        from sqlalchemy import inspect
        from sqlalchemy.schema import CreateIndex, CreateTable

        table = UserOidc.__table__
        dialect = sync_conn.dialect
        sync_conn.execute(CreateTable(table, if_not_exists=True))

        # MySQL 8.0 不接受 CREATE INDEX IF NOT EXISTS；MariaDB 与 SQLite 接受。
        index_if_not_exists = dialect.name == 'sqlite' or bool(
            getattr(dialect, 'is_mariadb', False)
        )
        existing = set()
        if not index_if_not_exists:
            try:
                existing = {
                    idx['name'] for idx in inspect(sync_conn).get_indexes(table.name)
                }
            except Exception:  # noqa: BLE001 - 查不到就当都不存在, 交给下面的建表去撞
                existing = set()
        for index in table.indexes:
            if index.name in existing:
                continue
            try:
                sync_conn.execute(CreateIndex(index, if_not_exists=index_if_not_exists))
            except Exception as e:  # noqa: BLE001 - 索引缺失只影响性能, 不阻断启动
                logger_db_converter.warning(
                    "创建 user_oidc 索引 %s 失败 (不影响正确性, 仅影响查询性能): %s",
                    index.name,
                    e,
                )

    try:
        async with engine.begin() as conn:
            await conn.run_sync(_create)
    except Exception as e:
        logger_db_converter.error(
            "创建 OIDC 绑定表 user_oidc 失败, OIDC 登录将不可用, 服务启动已中止: %s",
            e,
            exc_info=True,
        )
        raise OidcTableError("user_oidc table unavailable: %s" % (e,)) from e


class DBconverter:
    def __init__(self, path=config.sqlite3.path):
        self.path = path
        self.db = None

    async def convert_new_type(self, db: Optional[DB] = None):
        if db:
            self.db = db
        else:
            self.db = DB()
        exec_shell = self.db._execute  # pylint: disable=protected-access
        update_shell = self.db._update  # pylint: disable=protected-access

        async def _convert_task(group_with_underline: bool):
            async with self.db.transaction() as sql_session:
                await exec_shell(
                    "ALTER TABLE `task` RENAME TO `taskold`", sql_session=sql_session
                )
                if config.db_type == "sqlite3":
                    autokey = "AUTOINCREMENT"
                else:
                    autokey = "AUTO_INCREMENT"
                await exec_shell(
                    """CREATE TABLE IF NOT EXISTS `task` (
                `id` INTEGER PRIMARY KEY %s,
                `tplid` INT UNSIGNED NOT NULL,
                `userid` INT UNSIGNED NOT NULL,
                `disabled` TINYINT NOT NULL DEFAULT 0,
                `init_env` BLOB NULL,
                `env` BLOB NULL,
                `session` BLOB NULL,
                `retry_count` INT NOT NULL DEFAULT 8,
                `retry_interval` INT UNSIGNED NULL,
                `last_success` INT UNSIGNED NULL,
                `last_failed` INT UNSIGNED NULL,
                `success_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `last_failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `next` INT UNSIGNED NULL DEFAULT NULL,
                `note` VARCHAR(256) NULL,
                `ctime` INT UNSIGNED NOT NULL,
                `mtime` INT UNSIGNED NOT NULL,
                `ontimeflg` INT UNSIGNED NOT NULL DEFAULT 0,
                `ontime` VARCHAR(256) NOT NULL DEFAULT '00:10:00',
                `_groups` VARCHAR(256) NOT NULL DEFAULT 'None',
                `pushsw`  VARCHAR(128) NOT NULL DEFAULT '{\"logen\":false,\"pushen\":true}',
                `newontime`  VARCHAR(256) NOT NULL DEFAULT '{\"sw\":false,\"time\":\"00:10:10\",\"randsw\":false,\"tz1\":0,\"tz2\":0}'
                );"""
                    % autokey,
                    sql_session=sql_session,
                )
                if group_with_underline:
                    await exec_shell(
                        "INSERT INTO `task` SELECT `id`,`tplid`,`userid`,`disabled`,`init_env`,`env`,`session`,`retry_count`,`retry_interval`,`last_success`,`last_failed`,`success_count`,`failed_count`,`last_failed_count`,`next`,`note`,`ctime`,`mtime`,`ontimeflg`,`ontime`,`_groups`,`pushsw`,`newontime` FROM `taskold` ",
                        sql_session=sql_session,
                    )
                else:
                    await exec_shell(
                        "INSERT INTO `task` SELECT `id`,`tplid`,`userid`,`disabled`,`init_env`,`env`,`session`,`retry_count`,`retry_interval`,`last_success`,`last_failed`,`success_count`,`failed_count`,`last_failed_count`,`next`,`note`,`ctime`,`mtime`,`ontimeflg`,`ontime`,`groups`,`pushsw`,`newontime` FROM `taskold` ",
                        sql_session=sql_session,
                    )
                await exec_shell("DROP TABLE `taskold` ", sql_session=sql_session)

        async def _convert_tpl(group_with_underline: bool):
            async with self.db.transaction() as sql_session:
                await exec_shell(
                    "ALTER TABLE `tpl` RENAME TO `tplold`", sql_session=sql_session
                )
                if config.db_type == "sqlite3":
                    autokey = "AUTOINCREMENT"
                else:
                    autokey = "AUTO_INCREMENT"
                await exec_shell(
                    f"""CREATE TABLE IF NOT EXISTS `tpl` (
                `id` INTEGER NOT NULL PRIMARY KEY {autokey},
                `userid` INT UNSIGNED NULL,
                `siteurl` VARCHAR(256) NULL,
                `sitename` VARCHAR(128) NULL,
                `banner` VARCHAR(1024) NULL,
                `disabled` TINYINT NOT NULL DEFAULT 0,
                `public` TINYINT NOT NULL DEFAULT 0,
                `lock` TINYINT NOT NULL DEFAULT 0,
                `fork` INT UNSIGNED NULL,
                `har` MEDIUMBLOB NULL,
                `tpl` MEDIUMBLOB NULL,
                `variables` TEXT NULL,
                `interval` INT UNSIGNED NULL,
                `note` VARCHAR(1024) NULL,
                `success_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `last_success` INT UNSIGNED NULL,
                `ctime` INT UNSIGNED NOT NULL,
                `mtime` INT UNSIGNED NOT NULL,
                `atime` INT UNSIGNED NOT NULL,
                `tplurl` VARCHAR(1024) NULL DEFAULT '',
                `updateable` INT UNSIGNED NOT NULL DEFAULT 0,
                `_groups` VARCHAR(256) NOT NULL DEFAULT 'None'
                );""",
                    sql_session=sql_session,
                )
                if group_with_underline:
                    await exec_shell(
                        "INSERT INTO `tpl` SELECT `id`,`userid`,`siteurl`,`sitename`,`banner`,`disabled`,`public`,`lock`,`fork`,`har`,`tpl`,`variables`,`interval`,`note`,`success_count`,`failed_count`,`last_success`,`ctime`,`mtime`,`atime`,`tplurl`,`updateable`,`_groups` FROM `tplold` ",
                        sql_session=sql_session,
                    )
                else:
                    await exec_shell(
                        "INSERT INTO `tpl` SELECT `id`,`userid`,`siteurl`,`sitename`,`banner`,`disabled`,`public`,`lock`,`fork`,`har`,`tpl`,`variables`,`interval`,`note`,`success_count`,`failed_count`,`last_success`,`ctime`,`mtime`,`atime`,`tplurl`,`updateable`,`groups` FROM `tplold` ",
                        sql_session=sql_session,
                    )
                await exec_shell("DROP TABLE `tplold` ", sql_session=sql_session)

        async def _convert_user():
            async with self.db.transaction() as sql_session:
                await exec_shell(
                    "ALTER TABLE `user` RENAME TO `userold`", sql_session=sql_session
                )
                if config.db_type == "sqlite3":
                    autokey = "AUTOINCREMENT"
                else:
                    autokey = "AUTO_INCREMENT"
                await exec_shell(
                    """CREATE TABLE IF NOT EXISTS `user` (
                    `id` INTEGER NOT NULL PRIMARY KEY  %s,
                    `email` VARCHAR(256) NOT NULL,
                    `email_verified` TINYINT NOT NULL DEFAULT 0,
                    `password` VARBINARY(128) NOT NULL,
                    `password_md5` VARBINARY(128) NOT NULL DEFAULT '',
                    `userkey` VARBINARY(128) NOT NULL,
                    `nickname` VARCHAR(64) NULL,
                    `role` VARCHAR(128) NULL,
                    `ctime` INT UNSIGNED NOT NULL,
                    `mtime` INT UNSIGNED NOT NULL,
                    `atime` INT UNSIGNED NOT NULL,
                    `cip` VARBINARY(16) NOT NULL,
                    `mip` VARBINARY(16) NOT NULL,
                    `aip` VARBINARY(16) NOT NULL,
                    `skey` VARCHAR(128) NOT NULL DEFAULT '',
                    `barkurl` VARCHAR(128) NOT NULL DEFAULT '',
                    `wxpusher` VARCHAR(128) NOT NULL DEFAULT '',
                    `noticeflg` INT UNSIGNED NOT NULL DEFAULT 1,
                    `logtime`  VARCHAR(1024) NOT NULL DEFAULT '{"en":false,"time":"20:00:00","ts":0,"schanEn":false,"WXPEn":false}',
                    `status`  VARCHAR(1024) NOT NULL DEFAULT 'Enable',
                    `diypusher` VARCHAR(1024) NOT NULL DEFAULT '',
                    `qywx_token` VARCHAR(1024) NOT NULL DEFAULT '',
                    `qywx_webhook` VARCHAR(1024) NOT NULL DEFAULT '',
                    `tg_token` VARCHAR(1024) NOT NULL DEFAULT '',
                    `dingding_token` VARCHAR(1024) NOT NULL DEFAULT '',
                    `wxpusher_spt` VARCHAR(1024) NOT NULL DEFAULT '',
                    `push_batch` VARCHAR(1024) NOT NULL DEFAULT '{"sw":false,"time":0,"delta":86400}'
                    );"""
                    % autokey,
                    sql_session=sql_session,
                )
                await exec_shell(
                    "INSERT INTO `user` SELECT `id`,`email`,`email_verified`,`password`,`password_md5`,`userkey`,`nickname`,`role`,`ctime`,`mtime`,`atime`,`cip`,`mip`,`aip`,`skey`,`barkurl`,`wxpusher`,`noticeflg`,`logtime`,`status`,`diypusher`,`qywx_token`,`qywx_webhook`,`tg_token`,`dingding_token`,`wxpusher_spt`,`push_batch` FROM `userold` ",
                    sql_session=sql_session,
                )
                await exec_shell("DROP TABLE `userold` ", sql_session=sql_session)

        if config.db_type == "sqlite3":
            autokey = "AUTOINCREMENT"
            content_type = "TEXT"
        else:
            autokey = "AUTO_INCREMENT"
            content_type = "MEDIUMTEXT"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            await exec_shell(
                """CREATE TABLE IF NOT EXISTS `user` (
            `id` INTEGER NOT NULL PRIMARY KEY %s,
            `email` VARCHAR(256) NOT NULL,
            `email_verified` TINYINT NOT NULL DEFAULT 0,
            `password` VARBINARY(128) NOT NULL,
            `password_md5` VARBINARY(128) NOT NULL DEFAULT '',
            `userkey` VARBINARY(128) NOT NULL,
            `nickname` VARCHAR(64) NULL,
            `role` VARCHAR(128) NULL,
            `ctime` INT UNSIGNED NOT NULL,
            `mtime` INT UNSIGNED NOT NULL,
            `atime` INT UNSIGNED NOT NULL,
            `cip` VARBINARY(16) NOT NULL,
            `mip` VARBINARY(16) NOT NULL,
            `aip` VARBINARY(16) NOT NULL,
            `skey` VARCHAR(128) NOT NULL DEFAULT '',
            `barkurl` VARCHAR(128) NOT NULL DEFAULT '',
            `wxpusher` VARCHAR(128) NOT NULL DEFAULT '',
            `noticeflg` INT UNSIGNED NOT NULL DEFAULT 1,
            `logtime`  VARCHAR(1024) NOT NULL DEFAULT '{"en":false,"time":"20:00:00","ts":0,"schanEn":false,"WXPEn":false}',
            `status`  VARCHAR(1024) NOT NULL DEFAULT 'Enable',
            `diypusher` VARCHAR(1024) NOT NULL DEFAULT '',
            `qywx_token` VARCHAR(1024) NOT NULL DEFAULT '',
            `qywx_webhook` VARCHAR(1024) NOT NULL DEFAULT '',
            `tg_token` VARCHAR(1024) NOT NULL DEFAULT '',
            `dingding_token` VARCHAR(1024) NOT NULL DEFAULT '',
            `wxpusher_spt` VARCHAR(1024) NOT NULL DEFAULT '',
            `push_batch` VARCHAR(1024) NOT NULL DEFAULT '{"sw":false,"time":0,"delta":86400}'
            );"""
                % autokey
            )
            await exec_shell(f"""CREATE TABLE IF NOT EXISTS `tpl` (
            `id` INTEGER NOT NULL PRIMARY KEY {autokey},
            `userid` INT UNSIGNED NULL,
            `siteurl` VARCHAR(256) NULL,
            `sitename` VARCHAR(128) NULL,
            `banner` VARCHAR(1024) NULL,
            `disabled` TINYINT NOT NULL DEFAULT 0,
            `public` TINYINT NOT NULL DEFAULT 0,
            `lock` TINYINT NOT NULL DEFAULT 0,
            `fork` INT UNSIGNED NULL,
            `har` MEDIUMBLOB NULL,
            `tpl` MEDIUMBLOB NULL,
            `variables` TEXT NULL,
            `interval` INT UNSIGNED NULL,
            `note` VARCHAR(1024) NULL,
            `success_count` INT UNSIGNED NOT NULL DEFAULT 0,
            `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
            `last_success` INT UNSIGNED NULL,
            `ctime` INT UNSIGNED NOT NULL,
            `mtime` INT UNSIGNED NOT NULL,
            `atime` INT UNSIGNED NOT NULL,
            `tplurl` VARCHAR(1024) NULL DEFAULT '',
            `updateable` INT UNSIGNED NOT NULL DEFAULT 0,
            `_groups` VARCHAR(256) NOT NULL DEFAULT 'None',
            `init_env` TEXT NULL
            );""")
            await exec_shell(
                """CREATE TABLE IF NOT EXISTS `task` (
            `id` INTEGER NOT NULL PRIMARY KEY %s,
            `tplid` INT UNSIGNED NOT NULL,
            `userid` INT UNSIGNED NOT NULL,
            `disabled` TINYINT NOT NULL DEFAULT 0,
            `init_env` BLOB NULL,
            `env` BLOB NULL,
            `session` BLOB NULL,
            `retry_count` INT NOT NULL DEFAULT 8,
            `retry_interval` INT UNSIGNED NULL,
            `last_success` INT UNSIGNED NULL,
            `last_failed` INT UNSIGNED NULL,
            `success_count` INT UNSIGNED NOT NULL DEFAULT 0,
            `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
            `last_failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
            `next` INT UNSIGNED NULL DEFAULT NULL,
            `note` VARCHAR(256) NULL,
            `ctime` INT UNSIGNED NOT NULL,
            `mtime` INT UNSIGNED NOT NULL,
            `ontimeflg` INT UNSIGNED NOT NULL DEFAULT 0,
            `ontime` VARCHAR(256) NOT NULL DEFAULT '00:10:00',
            `_groups` VARCHAR(256) NOT NULL DEFAULT 'None',
            `pushsw`  VARCHAR(128) NOT NULL DEFAULT '{"logen":false,"pushen":true}',
            `newontime`  VARCHAR(256) NOT NULL DEFAULT '{"sw":false,"time":"00:10:10","randsw":false,"tz1":0,"tz2":0}'
            );"""
                % autokey
            )
            await exec_shell(f"""CREATE TABLE IF NOT EXISTS `tasklog` (
            `id` INTEGER NOT NULL PRIMARY KEY {autokey},
            `taskid` INT UNSIGNED NOT NULL,
            `success` TINYINT NOT NULL,
            `ctime` INT UNSIGNED NOT NULL,
            `msg` TEXT NULL
            );""")
            await exec_shell(f"""CREATE TABLE IF NOT EXISTS `push_request` (
            `id` INTEGER NOT NULL PRIMARY KEY {autokey},
            `from_tplid` INT UNSIGNED NOT NULL,
            `from_userid` INT UNSIGNED NOT NULL,
            `to_tplid` INT UNSIGNED NULL,
            `to_userid` INT UNSIGNED NULL,
            `status` TINYINT NOT NULL DEFAULT 0,
            `msg` VARCHAR(1024) NULL,
            `ctime` INT UNSIGNED NOT NULL,
            `mtime` INT UNSIGNED NOT NULL,
            `atime` INT UNSIGNED NOT NULL
            );""")
            await exec_shell(f"""CREATE TABLE IF NOT EXISTS `site` (
            `id` INTEGER NOT NULL PRIMARY KEY {autokey},
            `regEn` INT UNSIGNED NOT NULL DEFAULT 1,
            `MustVerifyEmailEn` INT UNSIGNED NOT NULL DEFAULT 0,
            `logDay` INT UNSIGNED NOT NULL DEFAULT 365,
            `repos` TEXT NOT NULL
            );""")
            await exec_shell(f"""CREATE TABLE IF NOT EXISTS `pubtpl` (
                `id` INTEGER NOT NULL PRIMARY KEY {autokey},
                `name` TEXT ,
                `author` TEXT ,
                `comments` TEXT ,
                `content` {content_type} ,
                `filename` TEXT,
                `date` TEXT,
                `version` TEXT,
                `url` TEXT,
                `update` TEXT,
                `reponame` TEXT,
                `repourl` TEXT,
                `repoacc` TEXT,
                `repobranch` TEXT,
                `commenturl` TEXT
            );""")
            await exec_shell(f"""CREATE TABLE IF NOT EXISTS `notepad` (
                `id` INTEGER NOT NULL PRIMARY KEY {autokey},
                `userid` INTEGER NOT NULL ,
                `notepadid` INTEGER NOT NULL ,
                `content` TEXT NULL
            );""")
            await exec_shell("""CREATE TABLE IF NOT EXISTS `task_extract` (
                `taskid` INT UNSIGNED NOT NULL PRIMARY KEY,
                `data` TEXT NULL,
                `ctime` INT UNSIGNED NOT NULL,
                `mtime` INT UNSIGNED NOT NULL
            );""")

        if config.db_type == "sqlite3":
            for each in ("email", "nickname"):
                await exec_shell(
                    f"""CREATE UNIQUE INDEX IF NOT EXISTS `ix_{self.db.user.__tablename__}_{each}` ON {self.db.user.__tablename__} ({each})"""
                )
        else:
            for each in ("email", "nickname"):
                try:
                    await exec_shell(
                        f"""ALTER TABLE `{self.db.user.__tablename__}` ADD UNIQUE INDEX `ix_{self.db.user.__tablename__}_{each}` ({each})"""
                    )
                except Exception as e:
                    logger_db_converter.debug(e)

        try:
            await self.db.task.list(limit=1, fields=("retry_count",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `task` ADD `retry_count` INT NOT NULL DEFAULT 8 "
            )

        try:
            await self.db.task.list(limit=1, fields=("retry_interval",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `task` ADD `retry_interval` INT UNSIGNED NULL "
            )

        try:
            await self.db.task.list(limit=1, fields=("ontimeflg",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `task` ADD `ontimeflg` INT UNSIGNED NOT NULL DEFAULT 0 "
            )

        try:
            await self.db.task.list(limit=1, fields=("ontime",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `task` ADD `ontime` VARCHAR(256) NOT NULL DEFAULT '00:10:00' "
            )

        try:
            await self.db.user.list(limit=1, fields=("skey",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `skey` VARBINARY(128) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("barkurl",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `barkurl` VARBINARY(128) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("wxpusher",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `wxpusher` VARBINARY(128) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("noticeflg",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `noticeflg` INT UNSIGNED NOT NULL DEFAULT 1 "
            )

        try:
            await self.db.user.list(limit=1, fields=("push_batch",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                'ALTER TABLE `user` ADD `push_batch` VARBINARY(1024) NOT NULL DEFAULT \'{"sw":false,"time":0,"delta":86400}\' '
            )

        for user in await self.db.user.list(fields=("id", "push_batch")):
            push_batch_i = json.loads(user["push_batch"])
            if not push_batch_i.get("delta"):
                push_batch_i["delta"] = 86400
                await self.db.user.mod(user["id"], push_batch=json.dumps(push_batch_i))

        try:
            await self.db.tpl.list(limit=1, fields=("tplurl",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `tpl` ADD `tplurl` VARCHAR(1024) NULL DEFAULT '' "
            )

        try:
            await self.db.tpl.list(limit=1, fields=("updateable",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `tpl` ADD `updateable` INT UNSIGNED NOT NULL DEFAULT 0 "
            )

        try:
            await self.db.task.list(limit=1, fields=("pushsw",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                'ALTER TABLE `task` ADD `pushsw` VARBINARY(128) NOT NULL DEFAULT \'{"logen":false,"pushen":true}\' '
            )

        try:
            await self.db.task.list(limit=1, fields=("newontime",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                'ALTER TABLE `task` ADD `newontime`  VARBINARY(256) NOT NULL DEFAULT \'{"sw":false,"time":"00:10:10","randsw":false,"tz1":0,"tz2":0 }\' '
            )

        try:
            await self.db.user.list(limit=1, fields=("logtime",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                'ALTER TABLE `user` ADD `logtime` VARBINARY(128) NOT NULL DEFAULT \'{"en":false,"time":"20:00:00","ts":0,"schanEn":false,"WXPEn":false}\' '
            )

        try:
            await self.db.user.list(limit=1, fields=("status",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `status`  VARBINARY(1024) NOT NULL DEFAULT 'Enable' "
            )

        try:
            temp = await self.db.site.get("1", fields=("regEn",))
            if not temp:
                raise Exception("for table site, new row will be created")
        except Exception as e:
            logger_db_converter.debug(e)
            insert = dict(
                regEn=1,
                repos='{"repos":[{"reponame":"default","repourl":"https://github.com/qd-today/templates","repobranch":"master","repoacc":false}], "lastupdate":0}',
            )
            await self.db.site._insert(Site(**insert))  # pylint: disable=protected-access

        try:
            await self.db.site.get("1", fields=("MustVerifyEmailEn",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `site` ADD `MustVerifyEmailEn`  INT UNSIGNED NOT NULL DEFAULT 0 "
            )

        try:
            groups = await self.db.task.list(limit=1, fields=("`groups`",))
            if groups:
                await _convert_task(group_with_underline=False)
        except Exception as e:
            if (
                str(e).find("has no attribute '`groups`'") < 0
                and str(e).find("no such column") > -1
            ):
                logger_db_converter.debug(e)

        try:
            await self.db.task.list(limit=1, fields=("_groups",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `task` ADD `_groups` VARCHAR(256) NOT NULL DEFAULT 'None' "
            )

        try:
            groups = await self.db.tpl.list(limit=1, fields=("`groups`",))
            if groups:
                await _convert_tpl(group_with_underline=False)
        except Exception as e:
            if (
                str(e).find("has no attribute '`groups`'") < 0
                and str(e).find("no such column") < 0
            ):
                logger_db_converter.debug(e)

        try:
            await self.db.tpl.list(limit=1, fields=("_groups",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `tpl` ADD `_groups` VARCHAR(256) NOT NULL DEFAULT 'None' "
            )

        try:
            tmp = await self.db.site.get("1", fields=("logDay",))
            tmp = tmp["logDay"]
        except Exception as e:
            logger_db_converter.debug(e)
            if (
                str(e).find("no such column") > -1
                or str(e).find("has no attribute") > -1
            ):
                await exec_shell(
                    "ALTER TABLE `site` ADD `logDay`  INT UNSIGNED NOT NULL DEFAULT 365 "
                )
            else:
                if config.db_type == "sqlite3":
                    autokey = ""
                else:
                    autokey = "AUTO_INCREMENT"
                await exec_shell(f"""CREATE TABLE IF NOT EXISTS `newsite` (
                            `id` INTEGER NOT NULL PRIMARY KEY {autokey},
                            `regEn` INT UNSIGNED NOT NULL DEFAULT 1,
                            `MustVerifyEmailEn` INT UNSIGNED NOT NULL DEFAULT 0,
                            `logDay` INT UNSIGNED NOT NULL DEFAULT 365
                            );""")
                await exec_shell(
                    "INSERT INTO `newsite` SELECT id,regEn,MustVerifyEmailEn,LogDay FROM `site`"
                )
                await exec_shell("DROP TABLE `site`")
                await exec_shell("CREATE TABLE `site` as select * from `newsite`")
                await exec_shell("DROP TABLE `newsite`")

        try:
            await self.db.user.list(limit=1, fields=("diypusher",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `diypusher`  VARCHAR(1024) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("qywx_token",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `qywx_token`  VARCHAR(1024) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("qywx_webhook",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `qywx_webhook`  VARCHAR(1024) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("tg_token",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `tg_token`  VARCHAR(1024) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("dingding_token",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `dingding_token`  VARCHAR(1024) NOT NULL DEFAULT '' "
            )

        try:
            await self.db.user.list(limit=1, fields=("wxpusher_spt",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell(
                "ALTER TABLE `user` ADD `wxpusher_spt`  VARCHAR(1024) NOT NULL DEFAULT '' "
            )

        if config.db_type == "sqlite3":
            try:
                conn = await aiosqlite.connect(f"{config.sqlite3.path}")
                conn.text_factory = bytes
                cursor = await conn.execute(
                    "SELECT id, password, userkey, password_md5 FROM user"
                )
                for row in await cursor.fetchall():
                    result = await update_shell(
                        update(User)
                        .where(User.id == row[0])
                        .values(password=row[1], userkey=row[2], password_md5=row[3])
                    )
                await cursor.close()

                cursor = await conn.execute(
                    "SELECT id, init_env, env, session FROM task"
                )
                for row in await cursor.fetchall():
                    result = await update_shell(
                        update(Task)
                        .where(Task.id == row[0])
                        .values(init_env=row[1], env=row[2], session=row[3])
                    )
                await cursor.close()

                cursor = await conn.execute("SELECT id, har, tpl FROM tpl")
                for row in await cursor.fetchall():
                    result = await update_shell(
                        update(Tpl)
                        .where(Tpl.id == row[0])
                        .values(har=row[1], tpl=row[2])
                    )
                await cursor.close()

                await conn.close()
            except Exception as e:
                raise e

        try:
            await self.db.user.list(limit=1, fields=("password_md5",))
        except Exception as e:
            logger_db_converter.debug(e)
            try:
                await exec_shell(
                    "ALTER TABLE `user` ADD  `password_md5` VARBINARY(128) NOT NULL DEFAULT '' "
                )
            except Exception as e:
                logger_db_converter.debug(e)

        try:
            for user in await self.db.user.list(fields=("id", "password_md5")):
                if isinstance(user["password_md5"], str) and re.match(
                    r"^[a-z0-9]{32}$", user["password_md5"]
                ):
                    password = (
                        await self.db.user.get(user["id"], fields=("password",))
                    )["password"]
                    await self.db.user.mod(
                        user["id"],
                        password_md5=crypto.password_hash(
                            user["password_md5"],
                            await self.db.user.decrypt(user["id"], password),
                        ),
                    )
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.user.list(limit=1, fields=("notepad",))
            for user in await self.db.user.list(fields=("id", "notepad")):
                await self.db.notepad.add(
                    dict(userid=user["id"], notepadid=1, content=user["notepad"])
                )
            await _convert_user()
        except Exception as e:
            if (
                str(e).find("has no attribute 'notepad'") < 0
                and str(e).find("no such column") < 0
            ):
                logger_db_converter.debug(e)
                raise e

        try:
            await self.db.user.list(limit=1, fields=("cip", "mip", "aip"))
            cip_is_num = False
            for row in await self.db.user.list(fields=("id", "cip")):
                cip = row["cip"]
                if len(cip) > 16:
                    cip = bytes()
                    await self.db.user.mod(id=row["id"], cip=cip)
                if str.isdigit(str(cip)):
                    cip_is_num = True
            if cip_is_num:
                await _convert_user()
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.site.get("1", fields=("repos",))
        except Exception as e:
            logger_db_converter.debug(e)
            if config.db_type == "sqlite3":
                await exec_shell(
                    """ALTER TABLE `site` ADD  `repos` TEXT NOT NULL DEFAULT '{"repos":[{"reponame":"default","repourl":"https://github.com/qd-today/templates","repobranch":"master","repoacc":false}], "lastupdate":0}' """
                )
            else:
                await exec_shell("""ALTER TABLE `site` ADD  `repos` TEXT """)
                await exec_shell(
                    """UPDATE `site` SET `repos` = '{"repos":[{"reponame":"default","repourl":"https://github.com/qd-today/templates","repobranch":"master","repoacc":false}], "lastupdate":0}' WHERE `site`.`id` = 1 """
                )

        try:
            tmp = (await self.db.site.get("1", fields=("repos",)))["repos"]
            if tmp is None or tmp == "":
                await exec_shell(
                    """UPDATE `site` SET `repos` = '{"repos":[{"reponame":"default","repourl":"https://github.com/qd-today/templates","repobranch":"master","repoacc":false}], "lastupdate":0}' WHERE `site`.`id` = 1 """
                )
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            repo = await self.db.site.get("1", fields=("repos",))
            if (
                isinstance(repo, dict)
                and repo.get("repos")
                and isinstance(repo["repos"], str)
                and repo["repos"].find("qiandao-today/templates") > 0
            ):
                async with self.db.transaction() as sql_session:
                    repos = json.loads(repo["repos"])
                    tmp = repos["repos"]
                    result = []
                    for _, j in enumerate(tmp):
                        if j["repourl"].find("qiandao-today/templates") > 0:
                            j["repourl"] = j["repourl"].replace(
                                "qiandao-today/templates", "qd-today/templates"
                            )
                            pubtpls = await self.db.pubtpl.list(
                                reponame=j["reponame"],
                                fields=("id",),
                                sql_session=sql_session,
                            )
                            for pubtpl in pubtpls:
                                await self.db.pubtpl.delete(
                                    pubtpl["id"], sql_session=sql_session
                                )
                        result.append(j)

                    await self.db.site.mod(
                        1,
                        repos=repo["repos"].replace(
                            "qiandao-today/templates", "qd-today/templates"
                        ),
                        sql_session=sql_session,
                    )
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.pubtpl.list(limit=1, fields=("commenturl",))
        except Exception as e:
            logger_db_converter.debug(e)
            if config.db_type == "sqlite3":
                await exec_shell(
                    """ALTER TABLE `pubtpl` ADD  `commenturl` TEXT NOT NULL DEFAULT ''; """
                )
            else:
                await exec_shell("""ALTER TABLE `pubtpl` ADD  `commenturl` TEXT """)
                await exec_shell("""UPDATE `pubtpl` SET `commenturl` = '' WHERE 1=1 """)

        try:
            await _convert_user()
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await _convert_task(group_with_underline=True)
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            # deepcode ignore change_to_is: use "is" will cause error
            result = await update_shell(
                update(Tpl)
                .where(Tpl.userid.is_(None))
                .where(Tpl.public == 0)
                .values(public=1)
            )
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.tpl.list(limit=1, fields=("init_env",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell("ALTER TABLE `tpl` ADD `init_env` TEXT NULL")

            env = Fetcher().jinja_env
            async with self.db.transaction() as sql_session:
                tpls = await self.db.tpl.list(
                    fields=("id", "userid", "tpl", "variables", "init_env"),
                    sql_session=sql_session,
                )
                for tpl in tpls:
                    if not tpl["init_env"]:
                        if not tpl["variables"]:
                            tpl["variables"] = "[]"
                        variables = json.loads(tpl["variables"])
                        init_env = {}
                        if variables:
                            _tpl = await self.db.user.decrypt(
                                0 if not tpl["userid"] else tpl["userid"],
                                tpl["tpl"],
                                sql_session=sql_session,
                            )
                            try:
                                ast = env.parse(_tpl)
                                for x in ast.find_all(Filter):
                                    if (
                                        x.name == "default"
                                        and isinstance(x.node, Name)
                                        and len(x.args) > 0
                                        and x.node.name in variables
                                        and x.node.name not in init_env
                                    ):
                                        try:
                                            init_env[x.node.name] = x.args[0].as_const()
                                        except Exception as e:
                                            logger_db_converter.debug(
                                                "Convert init_env error: %s",
                                                e,
                                                exc_info=True,
                                            )
                            except Exception as e:
                                logger_db_converter.debug(
                                    "Convert init_env error: %s", e, exc_info=True
                                )
                        await self.db.tpl.mod(
                            tpl["id"],
                            init_env=json.dumps(init_env),
                            sql_session=sql_session,
                        )

        # MySQL 存量库的 pubtpl.content 可能是 TEXT(64KB)，大模板的 base64 会触发 1406；
        # 仅在类型不是 MEDIUMTEXT 时变更，避免每次启动都重建表。
        if config.db_type != "sqlite3":
            try:
                result = await exec_shell(
                    "SELECT DATA_TYPE FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'pubtpl' "
                    "AND COLUMN_NAME = 'content'"
                )
                if (result.scalar() or "").lower() != "mediumtext":
                    await exec_shell(
                        "ALTER TABLE `pubtpl` MODIFY `content` MEDIUMTEXT NULL"
                    )
            except Exception as e:
                logger_db_converter.debug(e)

        # OIDC 账号绑定表: 失败必须阻断启动, 不允许静默降级 (见 ensure_user_oidc_table)
        await ensure_user_oidc_table()

        return
