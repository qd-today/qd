#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:

import json
import time

from sqlalchemy import INTEGER, Column, Integer, String, delete, select, update

from db.basedb import AlchemyMixin, BaseDB


class TaskExtract(BaseDB, AlchemyMixin):
    '''
    task extract db —— 每个任务最近一次成功执行时提取到的变量（分享率、上传量……）

    taskid, data(JSON: {"values": {name: value}, "labels": {name: label}}), ctime, mtime
    '''
    __tablename__ = 'task_extract'
    taskid = Column(Integer, primary_key=True)
    data = Column(String(4096), nullable=False)
    ctime = Column(INTEGER, nullable=False)
    mtime = Column(INTEGER, nullable=False)

    @staticmethod
    def collect(variables, fetch_tpl=None):
        '''从任务变量里筛出模板声明的提取结果（rule.extract_variables），并带上可选显示名 label。

        只收 extract_variables 里声明过的变量名：模板初始化变量（domain / cookie / retry_count 等）
        不是提取结果，且可能含凭据，绝不落库。
        跳过以下划线开头的内部变量（__log__、_name……）。
        '''
        names = []
        labels = {}
        if isinstance(fetch_tpl, dict):
            fetch_tpl = [fetch_tpl]
        for entry in fetch_tpl or []:
            if not isinstance(entry, dict):
                continue
            rule = entry.get('rule') or {}
            for item in rule.get('extract_variables') or []:
                if not isinstance(item, dict):
                    continue
                name = item.get('name')
                if not name or name.startswith('_') or name in names:
                    continue
                names.append(name)
                if item.get('label'):
                    labels[name] = item['label']
        values = {}
        for name in names:
            if name not in (variables or {}):
                continue
            value = variables[name]
            if isinstance(value, (list, tuple)):
                value = ', '.join(str(v) for v in value)
            values[name] = str(value).strip()
        return dict(values=values, labels={k: v for k, v in labels.items() if k in values})

    async def save(self, taskid, variables, fetch_tpl=None, sql_session=None):
        data = json.dumps(self.collect(variables, fetch_tpl), ensure_ascii=False)
        now = time.time()
        async with self.transaction(sql_session) as sql_session:
            result = await sql_session.execute(
                update(TaskExtract).where(TaskExtract.taskid == taskid).values(data=data, mtime=now)
            )
            if result.rowcount == 0:
                sql_session.add(TaskExtract(taskid=taskid, data=data, ctime=now, mtime=now))
        return True

    async def get(self, taskid, sql_session=None):
        result = await self._get(select(TaskExtract).where(TaskExtract.taskid == taskid), first=True, sql_session=sql_session)
        return self.to_dict(result) if result else None

    async def list_by_tasks(self, taskids, sql_session=None):
        if not taskids:
            return {}
        result = await self._get(select(TaskExtract).where(TaskExtract.taskid.in_(taskids)), sql_session=sql_session)
        out = {}
        for row in result or []:
            item = self.to_dict(row)
            try:
                item['data'] = json.loads(item['data'])
            except Exception:
                item['data'] = {}
            out[item['taskid']] = item
        return out

    def delete(self, taskid, sql_session=None):
        return self._delete(delete(TaskExtract).where(TaskExtract.taskid == taskid), sql_session=sql_session)
