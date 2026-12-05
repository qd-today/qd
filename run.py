# -*- coding: utf-8 -*-
# vim:fenc=utf-8
#
# Copyright © 2016 Binux <roy@binux.me>

import asyncio
import importlib.util
import json
import logging
import os
import platform
import sys

# 依赖装在服务目录的 .venv 里，启动命令却是 `python run.py`，靠 PATH 把 .venv/bin 置顶。
# 容器沿用旧镜像的环境变量、或热更新后只重启时，PATH 里没有 .venv/bin，python 落到
# 系统解释器上，第一条第三方导入就失败，容器随之进入重启循环。这里在导入第三方库
# 之前自纠：当前解释器缺依赖而 .venv 可用时，切换过去重新执行本脚本。
_VENV_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.venv')
_VENV_PYTHON = os.path.join(_VENV_DIR, 'bin', 'python')


def _ensure_venv_interpreter():
    # 用环境变量做一次性标记：切换后仍缺依赖时不再反复 exec，退回正常的 ImportError
    if os.environ.get('QD_VENV_BOOTSTRAPPED') or not os.access(_VENV_PYTHON, os.X_OK):
        return
    # 已在虚拟环境里（uv / venv 建的都有 pyvenv.cfg，sys.prefix 指向它）则无需处理
    if os.path.realpath(sys.prefix) == os.path.realpath(_VENV_DIR):
        return
    if importlib.util.find_spec('tornado') is not None:
        return
    os.environ['QD_VENV_BOOTSTRAPPED'] = '1'
    sys.stderr.write('[QD] 当前解释器 %s 缺少依赖，切换到 %s\n'
                     % (sys.executable, _VENV_PYTHON))
    sys.stderr.flush()
    try:
        # execv 不走 PATH，直接用绝对路径；环境变量随之继承，标记也一并生效
        os.execv(_VENV_PYTHON, [_VENV_PYTHON, os.path.abspath(__file__)] + sys.argv[1:])
    except OSError as e:
        sys.stderr.write('[QD] 切换解释器失败（%s），继续用当前解释器启动\n' % e)
        sys.stderr.flush()


_ensure_venv_interpreter()

import tornado.log
from tornado.httpserver import HTTPServer
from tornado.ioloop import IOLoop, PeriodicCallback

import config
from db import DB, db_converter
from db.basedb import engine
from libs.log import Log
from web.app import Application
from worker import BatchWorker, QueueWorker

if sys.getdefaultencoding() != 'utf-8':
    import importlib
    importlib.reload(sys)


def start_server():
    # init logging
    logger = Log().getlogger()
    logger_qd = Log('QD.Run').getlogger()

    if config.debug:
        channel = logging.StreamHandler(sys.stderr)
        channel.setFormatter(tornado.log.LogFormatter())
        channel.setLevel(logging.WARNING)
        logger_qd.addHandler(channel)

    if not config.accesslog:
        tornado.log.access_log.disabled = True
    else:
        tornado.log.access_log = Log('tornado.access').getlogger()
        # tornado.log.app_log = Log('tornado.application').getlogger()

    if len(sys.argv) > 2 and sys.argv[1] == '-p' and sys.argv[2].isdigit():
        port = int(sys.argv[2])
    else:
        port = config.port

    if platform.system() == 'Windows':
        config.multiprocess = False
    if config.multiprocess and config.autoreload:
        config.autoreload = False

    try:
        database = DB()
        converter = db_converter.DBconverter(database)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        run = asyncio.ensure_future(converter.convert_new_type(database) , loop=loop)
        loop.run_until_complete(run)

        default_version = json.load(open(os.path.join(os.path.dirname(__file__), 'version.json'), 'r', encoding='utf-8'))['version']
        app = Application(database, default_version)
        http_server = HTTPServer(app, xheaders=True)
        http_server.bind(port, config.bind)
        if config.multiprocess:
            http_server.start(num_processes=0)
        else:
            http_server.start()

        io_loop = IOLoop.instance()
        try:
            if config.worker_method.upper() == 'QUEUE':
                worker = QueueWorker(database)
                io_loop.add_callback(worker)
            elif config.worker_method.upper() == 'BATCH':
                worker = BatchWorker(database)
                PeriodicCallback(worker, config.check_task_loop).start()
            else:
                raise RuntimeError('worker_method must be Queue or Batch, please check config!')
        except Exception as e:
            logger.exception('worker start error: %s', e)
            raise KeyboardInterrupt() from e

        logger_qd.info("Http Server started on %s:%s", config.bind, port)
        io_loop.start()
    except KeyboardInterrupt :
        logger_qd.info("Http Server is being manually interrupted... ")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        run = asyncio.ensure_future(engine.dispose() , loop=loop)
        loop.run_until_complete(run)
        logger_qd.info("Http Server is ended. ")


if __name__ == "__main__":
    start_server()
