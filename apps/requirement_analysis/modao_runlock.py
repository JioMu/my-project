"""墨刀任务锁（Redis 实现 + 进程内降级，2026-11-24）。

为什么要有三种锁
----------------
1. **画布级运行锁**（``acquire_page_runs``）：同一 (任务, 画布) 只能有一条线程在跑。
   背景见 modao_views 里 proto 100 的实测记录——重复点击让同一画布被 4~7 条线程并行跑，
   2/3 的模型调用是重复的，产物还互相覆盖。
2. **任务级运行锁**（``acquire_proto_run``）：全量/选中联合运行会遍历所有画布，
   此时再单独跑某个画布 = 同一批画布重复处理，必须互斥。
3. **任务级写锁**（``proto_write_lock``）：画布级运行允许**不同画布并行**，但
   ``final_testpoints_json / status / current_stage / work_log`` 是单字段，
   两个线程"读旧值 → 算 → 写"会互相覆盖（生产实测合并条数 115 → 113 倒退）。

为什么用 Redis
--------------
锁只存在进程内存里时，一旦上 gunicorn 多 worker / 多副本就完全失效：
每个 worker 各有一份锁表，"同一画布只能一条线程"不成立，
``_recover_stale_designing`` 的"无锁 = 线程已死"判据也会误判（别的 worker 明明在跑）。
Redis 让锁与心跳判据对所有进程共享。

降级
----
Redis 连不上时**自动回落到进程内锁**（行为与旧实现完全一致），只在首次失败时打一次
warning，之后 30 秒内不再重试，避免每个请求都去等连接超时。
生产编排里没有 redis 服务时不会因此报错，只是失去跨进程保护。

一致性细节
----------
- 锁记录里带 ``started_ms``（6 小时兜底：线程异常退出没走到 finally 时自动失效）
  与 ``token``（释放时比对，避免误删别人的锁）。
- 加锁是多画布**整批原子**：任一面画布冲突就整批放弃，不会留下"部分画布已锁、请求却被拒"的幽灵锁。
- 减锁用 Lua 保证"比对 token + 删除"是原子的。
"""
import json
import logging
import os
import socket
import threading
import time
import uuid

logger = logging.getLogger(__name__)

try:
    import redis as _redis_lib
except Exception:                                    # pragma: no cover - 依赖缺失时纯内存运行
    _redis_lib = None

PAGE_RUN_STALE_SECONDS = 6 * 3600    # 脏锁兜底：超过这个时长视为线程已死
PROTO_RUN_STALE_SECONDS = 6 * 3600

# 执行者身份（2026-11-30）：锁记录里带 ``boot`` / ``host`` / ``pid``，
# 用来判断"这条锁的持有者是否还活着"。
#
# 为什么必须要它：Redis 是独立容器，**后端容器重启不会清空锁**。
# 重启后旧线程已死，但 lock 还在 key 里，``_recover_stale_designing`` 的
# "有锁 = 线程还活着" 判据就会失效 → 任务永远卡在 designing，
# 而且用户点重跑还会被 409 挡（只能干等 6 小时兜底）。
#
# ⚠️ 只用 boot 判断是不够的（2026-12-01 踩到）：boot 只能区分"是不是本进程"，
# 同容器里**另一个活进程**（manage.py shell / 运维脚本）持的锁 boot 也不同，
# 会被误判成"上一进程遗留"而被清掉，导致同一画布并发跑。
# 所以补 host + pid：同机可用 ``os.kill(pid, 0)`` 真实探测存活。
BOOT_ID = uuid.uuid4().hex
BOOT_MS = int(time.time() * 1000)
_HOST = socket.gethostname()
_PID = os.getpid()

_KEY_PREFIX = 'testhub:modao'
_PROTO_RUN_KEY = _KEY_PREFIX + ':proto_runs'          # hash: field=proto_id
_PAGE_RUN_KEY = _KEY_PREFIX + ':page_runs:%s'         # hash: field=page_id
_WRITE_LOCK_KEY = _KEY_PREFIX + ':write:%s'           # string: value=token
_HASH_TTL_MS = 24 * 3600 * 1000                       # hash 整体兜底 TTL，防止 key 永久堆积
_WRITE_LOCK_TTL_MS = 300 * 1000                       # 写锁临界区实测秒级，5 分钟足够
_WRITE_LOCK_WAIT_SECONDS = 300.0

# ---------------- Redis 客户端（懒加载 + 失败冷却） ----------------

_CLIENT = None
_CLIENT_LOCK = threading.Lock()
_CLIENT_FAILED_AT = 0.0
_RETRY_COOLDOWN_SECONDS = 30.0


def _redis_url():
    url = os.environ.get('REDIS_URL')
    if url:
        return url
    try:
        from django.conf import settings
        return getattr(settings, 'REDIS_URL', '') or ''
    except Exception:                                # pragma: no cover
        return ''


def get_client():
    """返回可用的 redis 客户端；不可用返回 None（调用方回落到进程内锁）。"""
    global _CLIENT, _CLIENT_FAILED_AT
    if _CLIENT is not None:
        return _CLIENT
    if _redis_lib is None:
        return None
    with _CLIENT_LOCK:
        if _CLIENT is not None:
            return _CLIENT
        if time.time() - _CLIENT_FAILED_AT < _RETRY_COOLDOWN_SECONDS:
            return None
        url = _redis_url()
        if not url:
            _CLIENT_FAILED_AT = time.time()
            logger.warning('[runlock] 未配置 REDIS_URL，任务锁回落到进程内实现（多 worker 下不互斥）')
            return None
        try:
            client = _redis_lib.Redis.from_url(
                url, socket_timeout=1.0, socket_connect_timeout=1.0, decode_responses=True)
            client.ping()
        except Exception as e:
            _CLIENT_FAILED_AT = time.time()
            logger.warning('[runlock] Redis 不可用（%s: %s），任务锁回落到进程内实现', type(e).__name__, e)
            return None
        _CLIENT = client
        logger.info('[runlock] 任务锁已启用 Redis: %s', url.rsplit('@', 1)[-1])
        return _CLIENT


def _degrade(exc):
    """Redis 中途出错：本次回落到内存，并进入冷却期（避免每个请求都卡超时）。"""
    global _CLIENT, _CLIENT_FAILED_AT
    with _CLIENT_LOCK:
        _CLIENT = None
        _CLIENT_FAILED_AT = time.time()
    logger.warning('[runlock] Redis 操作失败（%s: %s），本次回落到进程内锁', type(exc).__name__, exc)


def reset_backend():
    """清空客户端与冷却状态（测试/排障用：改完 REDIS_URL 后可立即重连）。"""
    global _CLIENT, _CLIENT_FAILED_AT
    with _CLIENT_LOCK:
        _CLIENT = None
        _CLIENT_FAILED_AT = 0.0


# ---------------- Lua 脚本 ----------------

# 批量加锁：同一 hash 内 field 级互斥；任一项冲突则整批放弃。
_LUA_ACQUIRE = """
local now = tonumber(ARGV[1])
local stale = tonumber(ARGV[2])
local force = (ARGV[3] == '1')
local conflicts = {}
for i = 5, #ARGV, 2 do
  local field = ARGV[i]
  local raw = redis.call('HGET', KEYS[1], field)
  if raw then
    local ok, rec = pcall(cjson.decode, raw)
    if ok then
      local started = tonumber(rec.started_ms or 0)
      local elapsed = now - started
      if elapsed >= 0 and elapsed < stale and not force then
        conflicts[#conflicts + 1] = cjson.encode({
          page_id = tonumber(field),
          action = rec.action or '',
          elapsed_sec = math.floor(elapsed / 1000)
        })
      end
    end
  end
end
if #conflicts > 0 then
  return conflicts
end
for i = 5, #ARGV, 2 do
  redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1])
end
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[4]))
return {}
"""

# 释放：只有 token 对得上才删（防止误删别人的锁 / 误删重新抢到的锁）
_LUA_RELEASE = """
local raw = redis.call('HGET', KEYS[1], ARGV[1])
if not raw then return 0 end
local ok, rec = pcall(cjson.decode, raw)
if ok and rec.token == ARGV[2] then
  return redis.call('HDEL', KEYS[1], ARGV[1])
end
return 0
"""

# ---------------- 进程内后端（Redis 不可用时） ----------------

_MEM_LOCK = threading.Lock()
_MEM_PAGE_RUNS = {}       # (proto_id, page_id) -> rec
_MEM_PROTO_RUNS = {}      # proto_id -> rec


def _mem_acquire_page_runs(proto_pk, page_ids, action, force):
    now = time.time()
    conflicts, keys = [], []
    with _MEM_LOCK:
        for pid in page_ids:
            key = (proto_pk, pid)
            rec = _MEM_PAGE_RUNS.get(key)
            if rec:
                elapsed = now - rec['started_ts']
                if elapsed < PAGE_RUN_STALE_SECONDS and not force:
                    conflicts.append({'page_id': pid, 'action': rec.get('action') or '',
                                      'elapsed_sec': int(elapsed)})
                    continue
            token = uuid.uuid4().hex
            _MEM_PAGE_RUNS[key] = {'action': action, 'started_ts': now,
                                   'thread': threading.current_thread().name, 'token': token}
            keys.append(('page', proto_pk, pid, token))
        if conflicts:
            for k in keys:                        # 整批放弃，避免幽灵锁
                _MEM_PAGE_RUNS.pop((k[1], k[2]), None)
            return conflicts, []
    return [], keys


def _mem_acquire_proto_run(proto_pk, action, force):
    now = time.time()
    with _MEM_LOCK:
        rec = _MEM_PROTO_RUNS.get(proto_pk)
        if rec:
            elapsed = now - rec['started_ts']
            if elapsed < PROTO_RUN_STALE_SECONDS and not force:
                return {'action': rec.get('action') or '', 'elapsed_sec': int(elapsed)}, None
        token = uuid.uuid4().hex
        _MEM_PROTO_RUNS[proto_pk] = {'action': action, 'started_ts': now,
                                     'thread': threading.current_thread().name, 'token': token}
        return None, ('proto', proto_pk, token)


def _mem_running_page_runs(proto_pk):
    now = time.time()
    out = []
    with _MEM_LOCK:
        for (pid, page_id), rec in list(_MEM_PAGE_RUNS.items()):
            if pid != proto_pk:
                continue
            elapsed = int(now - rec['started_ts'])
            if elapsed >= PAGE_RUN_STALE_SECONDS:
                _MEM_PAGE_RUNS.pop((pid, page_id), None)
                continue
            out.append({'page_id': page_id, 'action': rec.get('action') or '', 'elapsed_sec': elapsed})
    return sorted(out, key=lambda x: x['elapsed_sec'], reverse=True)


def _mem_running_proto_run(proto_pk):
    now = time.time()
    with _MEM_LOCK:
        rec = _MEM_PROTO_RUNS.get(proto_pk)
        if not rec:
            return None
        elapsed = int(now - rec['started_ts'])
        if elapsed >= PROTO_RUN_STALE_SECONDS:
            _MEM_PROTO_RUNS.pop(proto_pk, None)
            return None
        return {'action': rec.get('action') or '', 'elapsed_sec': elapsed}


def _mem_release(key):
    if not key:
        return
    with _MEM_LOCK:
        if key[0] == 'page':
            _MEM_PAGE_RUNS.pop((key[1], key[2]), None)
        else:
            _MEM_PROTO_RUNS.pop(key[1], None)


# ---------------- 运行锁：对外接口 ----------------

def _norm_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def acquire_page_runs(proto_id, page_ids, action, force=False):
    """为 (任务, 画布) 加运行锁。

    返回 ``(conflicts, keys)``：
      - conflicts 非空 → 调用方应拒绝本次请求（409），keys 为空（已回滚，不会半锁）；
      - conflicts 为空 → keys 是本次拿到的锁，必须交给 ``release_runs`` 释放。

    force=True 无视冲突强行接管（前端二次确认"强制重跑"后使用）。
    """
    proto_pk = _norm_int(proto_id)
    ids = [x for x in (_norm_int(i) for i in (page_ids or [])) if x is not None]
    if proto_pk is None or not ids:
        return [], []

    client = get_client()
    if client is None:
        return _mem_acquire_page_runs(proto_pk, ids, action, force)

    now_ms = int(time.time() * 1000)
    key = _PAGE_RUN_KEY % proto_pk
    args = [now_ms, PAGE_RUN_STALE_SECONDS * 1000, '1' if force else '0', _HASH_TTL_MS]
    tokens = {}
    for pid in ids:
        token = uuid.uuid4().hex
        tokens[pid] = token
        args.extend([str(pid), json.dumps({
            'action': action or '', 'started_ms': now_ms,
            'thread': threading.current_thread().name, 'token': token,
            'boot': BOOT_ID, 'host': _HOST, 'pid': _PID,
        })])
    try:
        raw = client.eval(_LUA_ACQUIRE, 1, key, *args)
    except Exception as e:
        _degrade(e)
        return _mem_acquire_page_runs(proto_pk, ids, action, force)

    conflicts = [json.loads(x) for x in (raw or [])]
    if conflicts:
        return conflicts, []
    return [], [('page', proto_pk, pid, tokens[pid]) for pid in ids]


def acquire_proto_run(proto_id, action, force=False):
    """任务级运行锁。返回 ``(conflict, key)``。"""
    proto_pk = _norm_int(proto_id)
    if proto_pk is None:
        return None, None

    client = get_client()
    if client is None:
        return _mem_acquire_proto_run(proto_pk, action, force)

    now_ms = int(time.time() * 1000)
    token = uuid.uuid4().hex
    args = [now_ms, PROTO_RUN_STALE_SECONDS * 1000, '1' if force else '0', _HASH_TTL_MS,
            str(proto_pk), json.dumps({
                'action': action or '', 'started_ms': now_ms,
                'thread': threading.current_thread().name, 'token': token,
                'boot': BOOT_ID, 'host': _HOST, 'pid': _PID,
            })]
    try:
        raw = client.eval(_LUA_ACQUIRE, 1, _PROTO_RUN_KEY, *args)
    except Exception as e:
        _degrade(e)
        return _mem_acquire_proto_run(proto_pk, action, force)

    conflicts = [json.loads(x) for x in (raw or [])]
    if conflicts:
        c = conflicts[0]
        return {'action': c.get('action') or '', 'elapsed_sec': int(c.get('elapsed_sec') or 0)}, None
    return None, ('proto', proto_pk, token)


def release_page_runs(keys):
    release_runs([k for k in (keys or []) if k])


def release_proto_run(key):
    release_runs([key] if key else [])


def release_runs(keys):
    """统一释放：画布级 ('page', proto_id, page_id, token) / 任务级 ('proto', proto_id, token)。"""
    if not keys:
        return
    client = get_client()
    if client is None:
        for k in keys:
            _mem_release(k)
        return
    for k in keys:
        try:
            if k[0] == 'page':
                client.eval(_LUA_RELEASE, 1, _PAGE_RUN_KEY % k[1], str(k[2]), k[3])
            else:
                client.eval(_LUA_RELEASE, 1, _PROTO_RUN_KEY, str(k[1]), k[2])
        except Exception as e:
            # 释放失败只会留下脏锁，由 started_ms 的 6 小时兜底清理，不必让调用方失败
            _degrade(e)


def running_page_runs(proto_id):
    """当前任务下正在运行的画布快照（供 detail / running 接口展示"生成中 + 已运行时长"）。"""
    proto_pk = _norm_int(proto_id)
    if proto_pk is None:
        return []
    client = get_client()
    if client is None:
        return _mem_running_page_runs(proto_pk)

    key = _PAGE_RUN_KEY % proto_pk
    try:
        data = client.hgetall(key)
    except Exception as e:
        _degrade(e)
        return _mem_running_page_runs(proto_pk)

    now_ms = int(time.time() * 1000)
    out, expired = [], []
    for field, raw in (data or {}).items():
        page_id = _norm_int(field)
        if page_id is None:
            continue
        try:
            rec = json.loads(raw)
        except Exception:
            expired.append(field)
            continue
        elapsed = int((now_ms - int(rec.get('started_ms') or 0)) / 1000)
        if elapsed >= PAGE_RUN_STALE_SECONDS:
            expired.append(field)
            continue
        out.append({'page_id': page_id, 'action': rec.get('action') or '',
                    'elapsed_sec': max(0, elapsed), 'boot': rec.get('boot') or '',
                    'host': rec.get('host') or '', 'pid': rec.get('pid')})
    if expired:
        try:
            client.hdel(key, *expired)          # 顺手清理脏锁，避免"永远显示生成中"
        except Exception:
            pass
    return sorted(out, key=lambda x: x['elapsed_sec'], reverse=True)


def running_proto_run(proto_id):
    """当前任务是否有任务级（全量/选中联合）运行在进行。"""
    proto_pk = _norm_int(proto_id)
    if proto_pk is None:
        return None
    client = get_client()
    if client is None:
        return _mem_running_proto_run(proto_pk)

    try:
        raw = client.hget(_PROTO_RUN_KEY, str(proto_pk))
    except Exception as e:
        _degrade(e)
        return _mem_running_proto_run(proto_pk)
    if not raw:
        return None
    try:
        rec = json.loads(raw)
    except Exception:
        return None
    elapsed = int((int(time.time() * 1000) - int(rec.get('started_ms') or 0)) / 1000)
    if elapsed >= PROTO_RUN_STALE_SECONDS:
        try:
            client.hdel(_PROTO_RUN_KEY, str(proto_pk))
        except Exception:
            pass
        return None
    return {'action': rec.get('action') or '', 'elapsed_sec': max(0, elapsed),
            'boot': rec.get('boot') or '', 'host': rec.get('host') or '',
            'pid': rec.get('pid')}


# ---------------- 存活判定与遗留锁清理（进程/容器重启后） ----------------

def _pid_alive(pid):
    """同机进程存活探测。容器内 pid 即容器命名空间内的 pid，行为一致。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:          # 进程存在但不属于本用户
        return True
    except Exception:
        return True
    return True


def is_run_alive(rec):
    """这条锁的持有者是否**仍然活着**（决定"有锁"能不能当作"任务在跑"的证据）。

    三层判断，从强到弱：
      ① ``boot`` 与本进程相同 → 就是本进程加的，必然活着；
      ② 同机（``host`` 相同）→ 用 ``os.kill(pid, 0)`` 真实探测：
         容器里跑 runserver，运维脚本/别的 shell 也可能加锁，这一步能区分"活进程"与"死进程遗留"；
      ③ 异机（多副本/多机）→ 探测不到，只承认"不确定"，返回 False（交给心跳判据兜底）。
    """
    if not rec:
        return False
    if (rec.get('boot') or '') == BOOT_ID:
        return True
    host = rec.get('host') or ''
    if host and host == _HOST:
        return _pid_alive(rec.get('pid'))
    return False


def _should_purge(rec):
    """该条锁是否确定是"死掉的执行者遗留"、可以安全删除。

    - 本进程的锁：绝不删；
    - 无 ``host`` 的旧格式记录：一定是本次部署前的进程写的（新代码必带 host），删；
    - 同机：pid 不存活才删；
    - 异机：无法探测，保守不删（由 6 小时 ``PAGE_RUN_STALE_SECONDS`` 兜底）。
    """
    if (rec.get('boot') or '') == BOOT_ID:
        return False
    host = rec.get('host') or ''
    if not host:
        return True
    if host != _HOST:
        return False
    return not _pid_alive(rec.get('pid'))


def purge_dead_runs(proto_id):
    """清理**持有者已死**的运行锁，返回删除条数。

    调用时机：``_recover_stale_designing`` 已判定任务死亡（无活锁 + 心跳停）之后。
    不清理的话，``_acquire_page_runs`` 会一直 409，把用户挡到 6 小时兜底。
    """
    proto_pk = _norm_int(proto_id)
    if proto_pk is None:
        return 0
    client = get_client()
    if client is None:
        # 进程内锁表随进程退出即消失，不存在遗留锁
        return 0
    deleted = 0
    for key in (_PAGE_RUN_KEY % proto_pk, _PROTO_RUN_KEY):
        try:
            data = client.hgetall(key) or {}
        except Exception as e:
            _degrade(e)
            return deleted
        dead = []
        for field, raw in data.items():
            if key == _PROTO_RUN_KEY and field != str(proto_pk):
                continue
            try:
                rec = json.loads(raw)
            except Exception:
                dead.append(field)
                continue
            if _should_purge(rec):
                dead.append(field)
        if not dead:
            continue
        try:
            deleted += client.hdel(key, *dead)
        except Exception as e:
            _degrade(e)
            return deleted
    if deleted:
        logger.warning('[runlock] proto %s 清理了 %d 条已死执行者的运行锁', proto_pk, deleted)
    return deleted



# ---------------- 任务级写锁（跨进程 + 可重入） ----------------

_MEM_WRITE_LOCKS = {}
_MEM_WRITE_GUARD = threading.Lock()
_LOCAL = threading.local()


def _mem_write_lock(proto_pk):
    with _MEM_WRITE_GUARD:
        lock = _MEM_WRITE_LOCKS.get(proto_pk)
        if lock is None:
            lock = threading.RLock()
            _MEM_WRITE_LOCKS[proto_pk] = lock
        return lock


def _depth_map():
    m = getattr(_LOCAL, 'depth', None)
    if m is None:
        m = {}
        _LOCAL.depth = m
    return m


def _token_map():
    m = getattr(_LOCAL, 'tokens', None)
    if m is None:
        m = {}
        _LOCAL.tokens = m
    return m


def _redis_write_acquire(key):
    """抢跨进程写锁，返回 token；拿不到（或 Redis 不可用）返回 None。"""
    client = get_client()
    if client is None:
        return None
    token = uuid.uuid4().hex
    deadline = time.time() + _WRITE_LOCK_WAIT_SECONDS
    while True:
        try:
            if client.set(key, token, nx=True, px=_WRITE_LOCK_TTL_MS):
                return token
        except Exception as e:
            _degrade(e)
            return None
        if time.time() > deadline:
            logger.warning('[runlock] 写锁等待超时（%s），继续以进程内锁运行', key)
            return None
        time.sleep(0.05)


def _redis_write_release(key, token):
    client = get_client()
    if client is None:
        return
    try:
        client.eval(
            "if redis.call('GET', KEYS[1]) == ARGV[1] then "
            "return redis.call('DEL', KEYS[1]) else return 0 end",
            1, key, token)
    except Exception as e:
        _degrade(e)


class _ProtoWriteLock:
    """任务级写锁：本进程内 RLock（可重入）+ Redis SET NX（跨进程）。

    先拿 RLock 再抢 Redis，保证同进程多线程不会空转轮询；
    重入时只加本地计数，不重复抢 Redis。
    """

    def __init__(self, proto_id):
        self.pid = _norm_int(proto_id) or 0
        self.key = _WRITE_LOCK_KEY % self.pid
        self.rlock = _mem_write_lock(self.pid)
        self.token = None

    def __enter__(self):
        self.rlock.acquire()
        depth = _depth_map()
        tokens = _token_map()
        depth[self.pid] = depth.get(self.pid, 0) + 1
        if depth[self.pid] == 1:
            # 首次进入才抢 Redis；重入直接复用同一 token（否则内层退出会把外层锁删掉）
            tokens[self.pid] = _redis_write_acquire(self.key)
        self.token = tokens.get(self.pid)
        return self

    def __exit__(self, exc_type, exc, tb):
        depth = _depth_map()
        tokens = _token_map()
        depth[self.pid] = max(0, depth.get(self.pid, 1) - 1)
        if depth[self.pid] == 0:
            token = tokens.pop(self.pid, None)
            if token:
                _redis_write_release(self.key, token)
        self.rlock.release()
        return False


def proto_write_lock(proto_id):
    """取任务级写锁（可重入）。用法：``with proto_write_lock(pid): ...``。

    Redis 不可用时退化为进程内 RLock（等价于 2026-11-24 之前的实现）。
    """
    return _ProtoWriteLock(proto_id)
