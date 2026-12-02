"""Bounded searches which survive an MCP client's short request timeout."""
from __future__ import annotations

import asyncio
import time
import uuid
import hashlib
import json
import os
import sqlite3
import subprocess
import zlib
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from dataclasses import dataclass
from typing import Annotated, Awaitable, Callable

from fastapi import Header, HTTPException
from fastapi.encoders import jsonable_encoder

from .models import SearchRequest, now
from .progress import current_job_id, current_progress, save_progress

AttemptKey = Annotated[str | None, Header(alias='Idempotency-Key', min_length=16, max_length=96,
                                          pattern=r'^[A-Za-z0-9:_-]+$')]
from .diagnostics import failure
from .budget import Budget,current_budget

JOB_RETENTION_SECONDS = 7 * 86400
JOB_CLEANUP_INTERVAL = 15 * 60
JOB_CLEANUP_BATCH = 128
JOB_COMPRESSION_THRESHOLD = 64 * 1024
COMPRESSED_JOB_PREFIX = b'GZ1:'


def process_started(pid):
    try:
        result = subprocess.run(['/bin/ps','-p',str(pid),'-o','lstart='],capture_output=True,
                                text=True,timeout=1,check=True,env={**os.environ,'LC_ALL':'C'})
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


@lru_cache(maxsize=1)
def own_process_started(pid):
    return process_started(pid)


def decode_job(data):
    if isinstance(data,bytes) and data.startswith(COMPRESSED_JOB_PREFIX):
        data = zlib.decompress(data[len(COMPRESSED_JOB_PREFIX):])
    return json.loads(data)


@dataclass
class _Outcome:
    result: dict | None = None
    failed: bool = False
    error: tuple[str, str] | None = None


@dataclass
class _Job:
    created: float
    task: asyncio.Task[_Outcome]
    expiration: asyncio.TimerHandle
    fingerprint: str
    progress: dict
    resume: dict | None
    result_saved: bool = False


class SearchJobs:
    def __init__(self, search: Callable[[SearchRequest], Awaitable[dict]], *,
                 ttl_seconds: float = 900, capacity: int = 8,
                 clock: Callable[[], float] = time.monotonic, diagnostics_path: Path | None = None,
                 storage_path: Path | None = None, resume_model=None):
        self.search = search
        self.ttl_seconds = ttl_seconds
        self.capacity = capacity
        self.clock = clock
        self.diagnostics_path = diagnostics_path
        self.jobs: dict[str, _Job] = {}
        self.storage_path=storage_path
        self.resume_model=resume_model
        self.handoffs=set()
        self.next_cleanup = 0
        if storage_path:
            with closing(sqlite3.connect(storage_path)) as db,db:
                db.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, state TEXT, data TEXT, updated REAL, owner INTEGER)')
                db.execute('''CREATE TABLE IF NOT EXISTS job_attempts(
                    key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, job_id TEXT NOT NULL)''')
                db.execute("CREATE INDEX IF NOT EXISTS finished_jobs_by_age ON jobs(updated) WHERE state='finished'")
                db.execute("CREATE INDEX IF NOT EXISTS job_attempt_by_job ON job_attempts(job_id)")
            storage_path.chmod(0o600)

    def _store(self,job_id,state,data,*,owner=None):
        if self.storage_path is None:return True
        try:
            encoded = json.dumps(jsonable_encoder(data), ensure_ascii=False, allow_nan=False)
            if state == 'finished' and len(encoded) >= JOB_COMPRESSION_THRESHOLD:
                plain = encoded.encode()
                compressed = COMPRESSED_JOB_PREFIX + zlib.compress(plain,level=1)
                if len(compressed) < len(plain):
                    encoded = compressed
            with closing(sqlite3.connect(self.storage_path, timeout=.25)) as db,db:
                db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?,?,?)',(job_id,state,encoded,time.time(),os.getpid() if owner is None else owner))
            return True
        except (sqlite3.Error, TypeError, ValueError):
            # The live task still owns its result; a later checkpoint or poll can retry.
            self._log_failure(job_id, 'job_checkpoint_failed')
            return False

    def _finished(self,job_id,task):
        if task.cancelled() or job_id in self.handoffs:return
        job=self.jobs.get(job_id)
        if job and job.result_saved:
            return
        outcome=task.result()
        data=({'status':'failed','error_code':outcome.error[0],'message':outcome.error[1]} if outcome.failed else outcome.result)
        saved=self._store(job_id,'finished',data)
        if job and saved:
            job.result_saved=True

    def _stored(self,job_id):
        if self.storage_path is None:return None
        try:
            with closing(sqlite3.connect(self.storage_path, timeout=.25)) as db:
                row=db.execute('SELECT state,data,owner,updated FROM jobs WHERE id=?',(job_id,)).fetchone()
        except sqlite3.Error:
            self._log_failure(job_id, 'job_checkpoint_unreadable')
            return {'job_id':job_id,'status':'failed','error_code':'job_checkpoint_unreadable',
                    'message':'Не удалось открыть сохранённый статус проверки.'}
        if not row:return None
        state,raw,owner,updated=row
        try:
            data=decode_job(raw)
            if not isinstance(data, dict):
                raise ValueError('Invalid job checkpoint')
        except (ValueError,zlib.error):
            self._log_failure(job_id, 'job_checkpoint_invalid')
            return {'job_id':job_id,'status':'failed','error_code':'job_checkpoint_invalid',
                    'message':'Сохранённый статус проверки повреждён.'}
        if state=='finished':return data
        alive=self._same_owner(owner,data.pop('_owner_started',None))
        if not alive or owner==os.getpid() or time.time()-updated>900:
            if self._try_recover(job_id):
                return None
            result={'job_id':job_id,'status':'stopped','stop_reason':'process_interrupted','partial':data.get('partial'),
                    'message':'Проверка была прервана. Завершённые результаты сохранены; старые цены не обновлялись.'}
            try:
                with closing(sqlite3.connect(self.storage_path,timeout=.25)) as db,db:
                    changed = db.execute("""
                        UPDATE jobs SET state='finished',data=?,updated=?,owner=?
                        WHERE id=? AND state='running' AND owner IS ? AND updated=?
                    """,(json.dumps(result,ensure_ascii=False), time.time(), os.getpid(),
                         job_id, owner, updated)).rowcount
                if changed:
                    return result
                with closing(sqlite3.connect(self.storage_path,timeout=.25)) as db:
                    latest = db.execute('SELECT state,data FROM jobs WHERE id=?',(job_id,)).fetchone()
                if latest and latest[0]=='finished':
                    return decode_job(latest[1])
            except (sqlite3.Error,ValueError,zlib.error):
                self._log_failure(job_id,'job_checkpoint_unreadable')
            # Another process may have acquired this job since the first read.
            return {'job_id':job_id,'status':'running','message':'Состояние задания перепроверяется.'}
        return {'job_id':job_id,'status':'running','progress':{k:v for k,v in data.items() if k!='_resume'},
                'message':'Задание работает в другом экземпляре сервера.'}

    @staticmethod
    def _owner_alive(owner):
        if not owner:
            return False
        try:
            os.kill(owner,0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _same_owner(self,owner,started):
        if not self._owner_alive(owner):
            return False
        if not started:
            return True
        live = process_started(owner)
        return not live or live==started

    def _recover(self, job_id):
        if not self.resume_model or len(self.jobs)>=self.capacity:
            return False
        with closing(sqlite3.connect(self.storage_path, timeout=.25)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT data,owner FROM jobs WHERE id=? AND state='running'",(job_id,)).fetchone()
            if not row:
                return False
            try:
                progress=decode_job(row[0])
                if self._same_owner(row[1],progress.pop('_owner_started',None)):
                    return False
                resume=progress.pop('_resume')
                remaining=resume['deadline']-time.time()
                if remaining<=3 or resume['restarts']>=1:
                    return False
                request=self.resume_model.model_validate(resume['request'])
                if progress.get('requests_used',0)>=request.max_requests:
                    return False
            except (ValueError,TypeError,KeyError,AttributeError,zlib.error):
                return False
            resume['restarts']+=1
            progress.update(resumed=True, phase='resuming')
            db.execute('UPDATE jobs SET data=?,owner=?,updated=? WHERE id=?',
                       (json.dumps(self._running_data(progress,resume),ensure_ascii=False),os.getpid(),time.time(),job_id))
        self._launch(request,job_id,progress,resume)
        return True

    def recover(self):
        if not self.resume_model:
            return
        try:
            with closing(sqlite3.connect(self.storage_path, timeout=.25)) as db:
                rows=db.execute("SELECT id FROM jobs WHERE state='running' AND updated>? ORDER BY updated DESC",
                                (time.time()-self.ttl_seconds,)).fetchall()
        except sqlite3.Error:
            self._log_failure('recover', 'job_checkpoint_unreadable')
            return
        for job_id, in rows:
            self._try_recover(job_id)

    def _try_recover(self, job_id):
        try:
            return self._recover(job_id)
        except sqlite3.Error:
            self._log_failure(job_id, 'job_checkpoint_unreadable')
            return False

    def _running(self,job_id,progress,resume,*,owner=None):
        self._store(job_id,'running',self._running_data(progress,resume,owner),owner=owner)

    @staticmethod
    def _running_data(progress,resume,owner=None):
        owner = os.getpid() if owner is None else owner
        data = {**progress,'_owner_started':own_process_started(owner) if owner==os.getpid() else process_started(owner)}
        if resume:
            data['_resume'] = resume
        return data

    def cleanup(self):
        if not self.storage_path or self.clock()<self.next_cleanup:
            return
        self.next_cleanup = self.clock()+JOB_CLEANUP_INTERVAL
        try:
            with closing(sqlite3.connect(self.storage_path,timeout=.05)) as db,db:
                db.execute('BEGIN IMMEDIATE')
                expired = db.execute("""
                    SELECT id FROM jobs WHERE state='finished' AND updated<?
                    ORDER BY updated LIMIT ?
                """,(time.time()-JOB_RETENTION_SECONDS,JOB_CLEANUP_BATCH)).fetchall()
                db.executemany('DELETE FROM job_attempts WHERE job_id=?',expired)
                db.executemany("DELETE FROM jobs WHERE id=? AND state='finished'",expired)
        except sqlite3.Error:
            self.next_cleanup = self.clock()+60
            self._log_failure('cleanup','job_cleanup_deferred')

    def _remove(self, job_id: str):
        job = self.jobs.pop(job_id, None)
        if job:
            job.expiration.cancel()
            if not job.task.done():
                job.task.cancel()

    def _prune(self):
        for job_id, job in list(self.jobs.items()):
            if self.clock() - job.created >= self.ttl_seconds:
                self._remove(job_id)

    def _log_failure(self, job_id, code):
        path = self.diagnostics_path
        if path is None: return
        try:
            try:
                rows = json.loads(path.read_text())
                if not isinstance(rows, list): rows = []
            except (OSError, ValueError): rows = []
            rows = rows[-199:] + [{'diagnostic_id':job_id, 'error_code':code, 'observed_at':now()}]
            temp = path.with_suffix('.tmp')
            fd = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w') as out:
                os.fchmod(out.fileno(), 0o600)
                json.dump(rows, out)
            temp.replace(path)
        except OSError: pass

    async def _execute(self, request: SearchRequest, progress: dict, job_id: str, resume) -> _Outcome:
        token = current_progress.set(progress)
        job_token = current_job_id.set(job_id)
        budget=Budget(request.max_requests,used=progress.get('requests_used',0))
        budget_token=current_budget.set(budget)
        def save():
            progress['requests_used']=budget.used
            self._running(job_id,progress,resume)
        saver_token=save_progress.set(save if self.storage_path else None)
        async def checkpoint():
            while True:
                await asyncio.sleep(5)
                save()
        saver=asyncio.create_task(checkpoint()) if self.storage_path else None
        started = time.monotonic()
        try:
            remaining=max(.1,resume['deadline']-time.time()) if resume else request.budget_seconds
            result=await asyncio.wait_for(self.search(request),remaining)
            result['request_budget']={'used':budget.used,'limit':budget.limit,'exhausted':budget.exhausted,
                'scope':'HTTP-запросы адаптеров и явные API-запросы фоновых процессов; загрузка ресурсов страницы браузером не учитывается'}
            worker_timing = {name:value for name,value in progress.items() if name in
                             {'worker_queue_seconds','worker_startup_seconds','worker_read_seconds'}}
            if worker_timing or hasattr(request, 'queue_id'):
                result['timing'] = {'elapsed_seconds':round(time.monotonic()-started,3), **worker_timing}
            progress['requests_used']=budget.used
            return _Outcome(result=result)
        except asyncio.TimeoutError:
            return _Outcome(result={'status':'stopped','stop_reason':'time_limit','partial':progress.get('partial'),'requests_used':budget.used})
        except asyncio.CancelledError:
            user_cancelled=progress.get('cancel_requested',False)
            return _Outcome(result={'status':'cancelled' if user_cancelled else 'stopped','stop_reason':'user_cancelled' if user_cancelled else 'process_interrupted','partial':progress.get('partial'),'requests_used':budget.used})
        except Exception as exc:
            # Browser/HTTP exceptions can contain private headers or tokens.
            error = failure(exc)
            self._log_failure(job_id, error[0])
            return _Outcome(failed=True, error=error)
        finally:
            progress['requests_used']=budget.used
            if saver:
                saver.cancel()
                await asyncio.gather(saver,return_exceptions=True)
            current_progress.reset(token)
            current_job_id.reset(job_token)
            current_budget.reset(budget_token)
            save_progress.reset(saver_token)

    async def cancel(self,job_id):
        job=self.jobs.get(job_id)
        if job is None:return {'status':'not_found','job_id':job_id}
        if not job.task.done():
            job.progress['cancel_requested']=True
            job.task.cancel()
            await asyncio.wait({job.task},timeout=12)
        result=await self.poll(job_id,wait_seconds=0)
        return {**result,'cancellation_scope':'Это общее задание; остановка действует для всех присоединившихся одинаковых запросов.'}

    @staticmethod
    def _fingerprint(request):
        payload = request.model_dump(mode='json')
        for key in ('sources', 'exclude'):
            if payload.get(key):
                payload[key] = sorted(set(payload[key]))
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def _launch(self,request,job_id,progress,resume):
        task=asyncio.create_task(self._execute(request.model_copy(deep=True),progress,job_id,resume))
        expiration=asyncio.get_running_loop().call_later(self.ttl_seconds,self._remove,job_id)
        self.jobs[job_id]=_Job(self.clock(),task,expiration,self._fingerprint(request),progress,resume)
        self._running(job_id,progress,resume)
        task.add_done_callback(lambda task:self._finished(job_id,task))

    def attempt_job(self, request, attempt_key):
        if not attempt_key or not self.storage_path:
            return None
        with closing(sqlite3.connect(self.storage_path)) as db:
            row = db.execute('SELECT fingerprint,job_id FROM job_attempts WHERE key=?',(attempt_key,)).fetchone()
        if row and row[0] != self._fingerprint(request):
            raise ValueError('Ключ попытки уже относится к другому запросу.')
        return row[1] if row else None

    def _claim_attempt(self, attempt_key, fingerprint, job_id, progress, resume):
        with closing(sqlite3.connect(self.storage_path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT fingerprint,job_id FROM job_attempts WHERE key=?',(attempt_key,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise ValueError('Ключ попытки уже относится к другому запросу.')
                return previous[1], False
            data = self._running_data(progress,resume)
            db.execute('INSERT INTO jobs VALUES(?,?,?,?,?)',(job_id,'running',json.dumps(data),time.time(),os.getpid()))
            db.execute('INSERT INTO job_attempts VALUES(?,?,?)',(attempt_key,fingerprint,job_id))
        return job_id, True

    async def start(self, request: SearchRequest, *, wait_seconds: float = 15, attempt_key=None) -> dict:
        self._prune()
        self.cleanup()
        if (existing := self.attempt_job(request, attempt_key)):
            return {'job_id':existing, **await self.poll(existing, wait_seconds=wait_seconds)}
        fingerprint=self._fingerprint(request)
        for key, job in self.jobs.items():
            if not attempt_key and not job.task.done() and job.fingerprint == fingerprint:
                return await self.poll(key, wait_seconds=wait_seconds)
        if len(self.jobs) >= self.capacity:
            # Retain in-progress work; only evict the oldest completed snapshot.
            finished = next((key for key, value in self.jobs.items() if value.task.done()), None)
            if finished is not None:
                self._remove(finished)
            else:
                return {"status": "busy", "message": "Уже выполняется много поисков. Дождитесь ранее начатого поиска."}
        job_id = uuid.uuid4().hex
        progress = {'phase': 'queued', 'completed': [], 'pending': [], 'partial': None}
        resume=None
        if self.resume_model:
            resume={'request':request.model_dump(mode='json'),'restarts':0,
                    'deadline':time.time()+request.budget_seconds}
            progress['deadline']=resume['deadline']
        launch = True
        if attempt_key and self.storage_path:
            job_id, launch = self._claim_attempt(attempt_key,fingerprint,job_id,progress,resume)
        if launch:
            self._launch(request,job_id,progress,resume)
        result = await self.poll(job_id, wait_seconds=wait_seconds)
        return {'job_id':job_id, **result} if attempt_key else result

    async def start_http(self, request, *, wait_seconds=0, attempt_key=None):
        try:
            return await self.start(request, wait_seconds=wait_seconds, attempt_key=attempt_key)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    async def poll(self, job_id: str, *, wait_seconds: float = 20) -> dict:
        self._prune()
        job = self.jobs.get(job_id)
        if job is None:
            saved=self._stored(job_id)
            if saved is not None:return saved
            job=self.jobs.get(job_id)
            if job is None:
                return {"job_id": job_id, "status": "not_found",
                        "message": "Поиск не найден или истёк срок хранения. Запустите новый поиск."}
        if not job.task.done() and wait_seconds > 0:
            # A polling timeout must never cancel or duplicate the actual search.
            await asyncio.wait({job.task}, timeout=max(0, min(wait_seconds, 20)))
        if job_id not in self.jobs:
            saved = self._stored(job_id)
            if saved is not None:
                return saved
            return {"job_id": job_id, "status": "not_found",
                    "message": "Истёк срок хранения поиска. Запустите новый поиск."}
        if job.task.done():
            if job.task.cancelled():
                return {"job_id": job_id, "status": "failed", "message": "Поиск был остановлен. Запустите новый поиск."}
            self._finished(job_id,job.task)
            outcome = job.task.result()
            if outcome.failed:
                return {"job_id": job_id, "status": "failed",
                        "error_code": outcome.error[0], "diagnostic_id": job_id,
                        "message": outcome.error[1]}
            # Preserve the normal result schema for fast calls and completed polls.
            return outcome.result
        self._running(job_id,job.progress,job.resume)
        return {"job_id": job_id, "status": "running", "next_tool": "get_grocery_search",
                "progress": dict(job.progress),
                "poll_wait_seconds": 20,
                "expires_in_seconds": max(0, int(self.ttl_seconds - (self.clock() - job.created))),
                "message": "Поиск продолжается. Вызовите get_grocery_search с этим job_id; повторно запускать поиск не нужно."}

    async def close(self):
        tasks = [job.task for job in self.jobs.values()]
        resumable={i:j for i,j in self.jobs.items() if j.resume and not j.task.done()
                   and not j.progress.get('cancel_requested')}
        self.handoffs.update(resumable)
        for job_id in list(self.jobs):
            self._remove(job_id)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for job_id,job in resumable.items():
            self.handoffs.discard(job_id)
            outcome=None if job.task.cancelled() else job.task.result()
            if outcome and (outcome.failed or (outcome.result or {}).get('stop_reason')!='process_interrupted'):
                self._finished(job_id,job.task)
            else:
                self._running(job_id,job.progress,job.resume,owner=0)
