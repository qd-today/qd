#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-09 17:52:49

import json
from codecs import escape_decode

from tornado.web import HTTPError, authenticated

import config
from libs import net_guard
from libs.parse_url import parse_url
from web.handlers.base import BaseHandler, logger_web_handler


class TPLPushHandler(BaseHandler):
    @authenticated
    async def get(self, tplid):
        # user = self.current_user
        tpl = await self.db.tpl.get(tplid, fields=('id', 'userid', 'sitename'))
        if not self.permission(tpl, 'w'):
            self.evil(+5)
            await self.finish('<span class="alert alert-danger">没有权限</span>')
            return
        tpls = await self.db.tpl.list(userid=None, limit=None, fields=('id', 'sitename', 'public'))
        for i, _ in enumerate(tpls):
            if tpls[i]['public'] == 2:
                tpls[i]['sitename'] += ' [已取消]'
        await self.render('tpl_push.html', tpl=tpl, tpls=tpls)

    @authenticated
    async def post(self, tplid):
        user = self.current_user
        tplid = int(tplid)
        async with self.db.transaction() as sql_session:
            tpl = await self.db.tpl.get(tplid, fields=('id', 'userid', ), sql_session=sql_session)
            if not self.permission(tpl, 'w'):
                self.evil(+5)
                await self.finish('<span class="alert alert-danger">没有权限</span>')
                return

            to_tplid = int(self.get_argument('totpl'))
            msg = self.get_argument('msg')
            if to_tplid == 0:
                to_tplid = None
                to_userid = None
            else:
                totpl = await self.db.tpl.get(to_tplid, fields=('id', 'userid', ), sql_session=sql_session)
                if not totpl:
                    self.evil(+1)
                    await self.finish('<span class="alert alert-danger">模板不存在</span>')
                    return
                to_userid = totpl['userid']

            await self.db.push_request.add(from_tplid=tpl['id'], from_userid=user['id'],
                                           to_tplid=to_tplid, to_userid=to_userid, msg=msg, sql_session=sql_session)
            await self.db.tpl.mod(tpl['id'], lock=True, sql_session=sql_session)

        self.redirect('/pushs')


class TPLVarHandler(BaseHandler):
    async def get(self, tplid):
        # user = self.current_user
        tpl = await self.db.tpl.get(tplid, fields=('id', 'note', 'userid', 'sitename', 'siteurl', 'variables', 'init_env'))
        if not self.permission(tpl):
            self.evil(+5)
            await self.finish('<span class="alert alert-danger">没有权限</span>')
            return
        if not tpl['init_env']:
            tpl['init_env'] = '{}'
        await self.render('task_new_var.html', tpl=tpl, variables=json.loads(tpl['variables']), init_env=json.loads(tpl['init_env']))


class TPLDelHandler(BaseHandler):
    @authenticated
    async def post(self, tplid):
        # user = self.current_user
        async with self.db.transaction() as sql_session:
            tpl = self.check_permission(await self.db.tpl.get(tplid, fields=('id', 'userid', 'public'), sql_session=sql_session), 'w')
            if tpl['public'] == 1:
                prs = await self.db.push_request.list(to_tplid=tplid, fields=('id', ), sql_session=sql_session)
                for pr in prs:
                    await self.db.push_request.mod(pr['id'], status=self.db.push_request.CANCEL, sql_session=sql_session)
            await self.db.tpl.delete(tplid, sql_session=sql_session)

        self.redirect('/my/')


class TPLRunHandler(BaseHandler):
    async def post(self, tplid):
        self.evil(+5)
        user = self.current_user
        data = {}
        try:
            if 'json' in self.request.headers['Content-Type']:
                self.request.body = self.request.body.replace(
                    b'\xc2\xa0', b' ')
                data = json.loads(self.request.body)
        except Exception as e:
            logger_web_handler.debug('TPLRunHandler post error: %s', e, exc_info=config.traceback_print)

        tplid = tplid or data.get(
            'tplid') or self.get_argument('_binux_tplid', None)
        tpl = dict()
        fetch_tpl = None
        async with self.db.transaction() as sql_session:
            if tplid:
                tpl = self.check_permission(await self.db.tpl.get(tplid, fields=('id', 'userid', 'sitename',
                                                                                 'siteurl', 'tpl', 'interval', 'last_success'), sql_session=sql_session))
                fetch_tpl = await self.db.user.decrypt(tpl['userid'], tpl['tpl'], sql_session=sql_session)

            if not fetch_tpl:
                # 自带模板（body 或查询参数）必须绑定主体：匿名只允许按 id 跑公开模板
                supplied = data.get('tpl')
                if supplied is None:
                    raw = self.get_argument('tpl', None)
                    if raw is not None:
                        try:
                            supplied = json.loads(raw)
                        except Exception as e:
                            logger_web_handler.debug(
                                "parse json error: %s", e, exc_info=config.traceback_print
                            )
                            raise HTTPError(400) from e

                if supplied is not None:
                    if not user:
                        await self.render(
                            'tpl_run_failed.html',
                            log="游客仅可运行公开模板，自定义模板请先登录。",
                        )
                        return
                    fetch_tpl = supplied
                elif not user:
                    return await self.render('tpl_run_failed.html', log="请先登录!")
                else:
                    raise HTTPError(400)

            env = data.get('env')
            if not env:
                try:
                    env = dict(
                        variables=json.loads(self.get_argument('env')),
                        session=[]
                    )
                except Exception as e:
                    logger_web_handler.debug("parse json error: %s", e, exc_info=config.traceback_print)
                    raise HTTPError(400) from e

            subject = net_guard.subject_of(user)
            try:
                # 模板与任务编辑页历史上分别使用 _binux_proxy / _proxy，两个键都要检查，
                # 只挡一个会被另一个绕过；匿名主体一律不使用自定义代理。
                proxy_spec = (
                    env['variables'].get('_binux_proxy')
                    or env['variables'].get('_proxy')
                )
                url = parse_url(proxy_spec) if subject != "anon" else None
                if url:
                    proxy = {
                        'scheme': url['scheme'],
                        'host': url['host'],
                        'port': url['port'],
                        'username': url['username'],
                        'password': url['password']
                    }
                    result, _ = await self.fetcher.do_fetch(
                        fetch_tpl, env, [proxy], subject=subject
                    )
                elif self.current_user:
                    result, _ = await self.fetcher.do_fetch(
                        fetch_tpl, env, subject=subject
                    )
                else:
                    result, _ = await self.fetcher.do_fetch(
                        fetch_tpl, env, proxies=[], subject=subject
                    )
            except Exception as e:
                userid = (user or {}).get('id', -1) or -1
                tpl_id = int(tplid) if str(tplid).isdigit() else -1
                logger_web_handler.error('UserID:%d tplID:%d failed! \r\n%s', userid, tpl_id, str(e).replace('\\r\\n', '\r\n'), exc_info=config.traceback_print)
                await self.render('tpl_run_failed.html', log=str(e))
                return

            if tpl:
                await self.db.tpl.incr_success(tpl['id'], sql_session=sql_session)
        await self.render('tpl_run_success.html', log=result.get('variables', {}).get('__log__'))
        return


class PublicTPLHandler(BaseHandler):
    async def get(self):
        tpls = await self.db.tpl.list(userid=None, public=1, limit=None, fields=('id', 'siteurl', 'sitename', 'banner', 'note', 'disabled', 'lock', 'last_success', 'ctime', 'mtime', 'fork', 'success_count'))
        tpls = sorted(tpls, key=lambda t: -t['success_count'])

        await self.render('tpls_public.html', tpls=tpls)


class TPLGroupHandler(BaseHandler):
    @authenticated
    async def get(self, tplid):
        user = self.current_user
        group_now = self.check_permission(
            await self.db.tpl.get(tplid, fields=('userid', '_groups')), 'r'
        )['_groups']
        # tasks = []
        _groups = []
        tpls = await self.db.tpl.list(userid=user['id'], fields=('_groups',), limit=None)
        for tpl in tpls:
            temp = tpl['_groups']
            if temp not in _groups:
                _groups.append(temp)

        await self.render('tpl_setgroup.html', tplid=tplid, _groups=_groups, groupNow=group_now)

    @authenticated
    async def post(self, tplid):
        self.check_permission(
            await self.db.tpl.get(tplid, fields=('userid',)), 'w'
        )
        envs = {}
        for key in self.request.body_arguments:
            envs[key] = self.get_body_arguments(key)
        new_group = envs['New_group'][0].strip()

        if new_group != "":
            target_group = new_group
        else:
            for key, value in envs.items():
                if value[0] == 'on':
                    target_group = escape_decode(
                        key.strip()[2:-1], "hex-escape")[0].decode('utf-8')
                    break
                target_group = 'None'

        await self.db.tpl.mod(tplid, _groups=target_group)

        self.redirect('/my/')


handlers = [
    (r'/tpl/(\d+)/push', TPLPushHandler),
    (r'/tpl/(\d+)/var', TPLVarHandler),
    (r'/tpl/(\d+)/del', TPLDelHandler),
    (r'/tpl/?(\d+)?/run', TPLRunHandler),
    (r'/tpls/public', PublicTPLHandler),
    (r'/tpl/(\d+)/group', TPLGroupHandler),
]
