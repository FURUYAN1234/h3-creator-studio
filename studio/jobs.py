"""スタジオ共通のジョブ実行: レーンごとの順番と、仕事を割り当てる dispatcher。

ジョブは「エンジンを ensure(必要なら載せ替え)→ 種類ごとのハンドラがエンジンの API を呼ぶ」の順に流れる。
レーンはエンジンごとに 1 本(同じエンジンの仕事は 1 つずつ)。GPU を使わない仕事(component=None)は CPU のレーンで、2 本まで同時に走る。
別のレーンの仕事は並行に走るが、GPU に同時に載るかは scheduler の判定による(exclusive なら エンジン 1 つずつ、share なら利用枠が収まるかぎり)。
"""
import asyncio
import logging
import time
import uuid
from collections import Counter, OrderedDict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx
import psutil

from . import procman
from .ledger import Ledger
from .scheduler import Scheduler, SwitchError

log = logging.getLogger("studio.jobs")

KEEP_JOBS = 200
TERMINAL = ("completed", "failed", "cancelled")
CPU_LANE = "cpu"
CPU_SLOTS = 2                         # CPU のレーンで同時に走らせる数
WAIT_ORDER = "順番を待っています"
WAIT_PREPARE = "エンジンを準備しています"
LOW_RAM_BYTES = 32 * 1024 ** 3        # 搭載 RAM がこれ未満なら、GPU の仕事の前に、待機中の CPU の手伝い(読み上げ・同梱 LLM)を止める([gpu] free_cpu_engines = auto)
FREE_CPU_SETTINGS = ("auto", "always", "never")
MSG_FREE_CPU = "メモリを空けています(読み上げ・同梱 LLM を止めます)"
RETRY_COMPONENTS = ("h3", "h3image", "ace")    # エンジンが途中で終了していたら、1 回だけ起動し直してやり直すジョブのエンジン
DEATH_GRACE_S = 30.0                  # 通信が途切れたとき、エンジンのプロセスが終わったと分かるまで待つ上限。GPU を使うプロセスは、ソケットが閉じてから
                                      # OS が片づけ終わる(poll で終了が見える)まで数秒かかる(2026-11-26 の実機: すぐ確かめると、まだ生きて見えた)
DEATH_POLL_S = 0.5
DIED_TAIL_LINES = 3                   # 失敗の理由に入れる、エンジンのログの末尾の行数(log_tail にはもっと入れる)
DISPATCH_POLL_S = 2.0                 # 状態の通知が無くても、この間隔で割り当てを見直す(外部のエンジンが止まって VRAM が空いた、など)


class JobFailed(Exception):
    """ハンドラが利用者向けの失敗理由を伝えるための例外。"""

    def __init__(self, message: str, log_tail: str = ""):
        super().__init__(message)
        self.message, self.log_tail = message, log_tail


class JobCancelled(Exception):
    """エンジンが中断(interrupted)を報告した。"""


class EngineDied(JobFailed):
    """ジョブの最中に、自分で起動したエンジンのプロセスが終わっていた(RAM 不足で OS に止められた、など。2026-11-26 の Windows の実機)。"""


def transport_error(e: Optional[BaseException]) -> bool:
    """失敗の元(__cause__ / __context__ をたどる)に、通信の途切れ(httpx.TransportError: 接続できない・応答の途中で切れた、など)があるか。
    ハンドラは httpx の例外を JobFailed に包み直すので、包んだ側だけを見ても分からない。"""
    seen: set = set()
    while e is not None and id(e) not in seen:
        if isinstance(e, httpx.TransportError):
            return True
        seen.add(id(e))
        e = e.__cause__ or e.__context__
    return False


def should_free_cpu(setting, total_bytes) -> bool:
    """GPU の仕事の前に、待機中の CPU の手伝いを止めるか。always / never はそのまま、auto(と読めない値)は搭載 RAM が 32GiB 未満のとき。"""
    value = str(setting or "auto").strip().lower()
    if value == "always":
        return True
    if value == "never":
        return False
    return total_bytes is not None and total_bytes < LOW_RAM_BYTES


def total_ram_bytes():
    try:
        return psutil.virtual_memory().total
    except Exception:  # noqa: BLE001  分からなければ止めない
        return None


def died_message(label: str, tail: str) -> str:
    """エンジンが終了していたときの、利用者向けの文(ログの末尾の数行を 1 行にして添える)。"""
    lines = [ln.strip() for ln in (tail or "").splitlines() if ln.strip()][-DIED_TAIL_LINES:]
    last = " / ".join(lines)[-400:] or "(ログがありません)"
    return f"{label} が終了していました(RAM 不足の可能性があります)。ログの最後: {last}"


@dataclass
class Job:
    id: str
    tab: str                      # image / video / music(画面の /api/jobs)、mv / short / edit(制作・編集の管理役が入れるジョブ)
    kind: str                     # 例: h3image.t2i
    params: dict
    status: str = "queued"        # queued / preparing / running / completed / failed / cancelled
    progress: float = 0.0
    message: str = WAIT_ORDER
    lane: str = ""                # エンジンの名前(h3 など)か "cpu"。同じレーンの仕事は 1 つずつ走る
    wait_reason: Optional[str] = WAIT_ORDER    # 待っている理由: 順番 / GPU の空き(xx が生成中)/ エンジンの準備(走り出したら None)
    error: Optional[str] = None
    log_tail: str = ""
    created: float = field(default_factory=time.time)
    started: Optional[float] = None
    finished: Optional[float] = None
    outputs: list = field(default_factory=list)   # 生成物の ID
    steps: list = field(default_factory=list)     # 載せ替えの経過(scheduler の Operation の文言)
    result: dict = field(default_factory=dict)    # エンジンが返した実測(秒数・VRAM など)
    remote_id: Optional[str] = None               # エンジン側のジョブ ID(中止に使う)
    cancel_requested: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Ctx:
    """ハンドラに渡す道具一式。transport はテストで httpx.MockTransport を差し込む口。"""
    sched: Scheduler
    ledger: Ledger
    outputs_dir: Path
    transport: object = None
    llm: object = None            # studio.llm.Llm(歌詞づくりなど、LLM を使う prepare が使う)
    tts: object = None            # studio.tts.Tts(ショート動画が、セリフ・ナレーションの読み上げに使う)
    free_cpu_engines: str = "never"   # [gpu] free_cpu_engines(auto / always / never)。main は studio.toml の値(既定 auto)を入れる
    muse: object = None           # studio.muse.MuseCredentialStore。キーはプロセスメモリだけに置く


@dataclass
class Handler:
    component: Optional[str]                                  # ensure するエンジン名(レーンもこれ)。GPU を使わない CPU の仕事は None(gpu も False に)
    normalize: Callable                                       # (kind, params, ledger) -> params(検証・整形済み)。不正なら ValueError
    run: Callable[[Job, Ctx], Awaitable[None]]
    cancel: Callable[[Job, Ctx], Awaitable[None]]
    prepare: Optional[Callable[[Job, Ctx], Awaitable[None]]] = None   # エンジンを ensure する前の下ごしらえ(LLM の仕事など)
    gpu: bool = True                                                    # GPU を使う(LLM を止めてから ensure する)
    record: Optional[Callable[[dict], dict]] = None                     # 台帳(jobs 表)に残す params を作る。無ければ params そのまま
                                                                        # (編集のジョブは state の写しを持つので、指紋だけを残す。写しはメモリのジョブにだけ)


COMPONENT_NAMES = {"h3": "動画(MiniMax-H3)", "h3image": "画像(MiniMax-H3-Image)", "ace": "音楽(ACE-Step)"}


class JobRunner:
    def __init__(self, ctx: Ctx, handlers: dict, step_poll_s: float = 0.3, cpu_slots: int = CPU_SLOTS):
        self.ctx, self.handlers, self.step_poll_s, self.cpu_slots = ctx, handlers, step_poll_s, cpu_slots
        self.jobs: OrderedDict[str, Job] = OrderedDict()
        self.current: Optional[Job] = None     # 互換: いちばん最近に走り始めたジョブ(同時に複数走るので、全部は running())
        self.done_counter = 0                  # 終わったジョブの数(画面が、自分の知らないジョブの完了に気づく目印)
        self._gpu_claimed: set = set()         # GPU を占めているジョブの ID(LLM を止めてから終わるまで)
        self._tasks: dict = {}                 # 割り当て済み(準備中・実行中)のジョブの ID -> タスク。始めた順
        self._reserved: dict = {}              # ジョブの ID -> 載せるために降ろすエンジン(載せ終わるまで、後の仕事をそこに入れない)
        self._finished_hooks: list = []        # ジョブが終わったときに呼ぶ関数(on_finished)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake: Optional[asyncio.Event] = None
        self._dispatcher: Optional[asyncio.Task] = None
        self._stopping = False

    # ---- 起動と停止 ----

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._wake, self._stopping = asyncio.Event(), False
        self._dispatcher = asyncio.create_task(self._dispatch_loop(), name="job-dispatcher")
        watch = getattr(self.ctx.sched, "watch", None)
        if watch is not None:
            watch(self.wake)       # エンジンが ready になった・仕事中の印が外れた、で割り当てを見直す

    async def stop(self) -> None:
        self._stopping = True
        tasks = [t for t in (self._dispatcher, *self._tasks.values()) if t is not None]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._dispatcher = None

    def wake(self) -> None:
        """割り当てを見直させる(別のスレッド、たとえば同期の API ルートからも呼べる)。"""
        loop = self._loop
        if loop is None or self._wake is None:
            return
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            self._wake.set()
        else:
            loop.call_soon_threadsafe(self._wake.set)

    def on_finished(self, callback: Callable[[Job], None]) -> None:
        """ジョブが終わった(完了・失敗・中止のどれでも)ときに callback(job) を呼ぶ関数を登録する。MV の管理役が、次の仕事を入れるのに使う。
        呼ぶのは、そのジョブの後片づけ(レーンを空ける・仕事中の印を外す)が済んだ直後のイベントループなので、callback の中で submit してよい。
        callback は普通の関数(コルーチンではない)。例外は記録するだけで、他の callback やジョブには響かない。管理役の停止中は呼ばない。"""
        self._finished_hooks.append(callback)

    def _notify_finished(self, job: Job) -> None:
        for callback in list(self._finished_hooks):
            try:
                callback(job)
            except Exception:  # noqa: BLE001  通知先の失敗で、ジョブの実行を止めない
                log.exception("ジョブ完了の通知に失敗: %s", job.id)

    def _is_gpu(self, job: Job) -> bool:
        handler = self.handlers.get(job.kind)
        return bool(handler and handler.gpu and handler.component)

    def is_generating(self) -> bool:
        """GPU で生成している最中か(共有 GPU メモリの警告の判定に使う)。GPU を使うジョブのどれかが走っていれば True。"""
        return any(j.status == "running" and self._is_gpu(j) for j in list(self.jobs.values()))

    def gpu_busy(self) -> bool:
        """GPU を使うジョブが、LLM を止めてから終わるまでの間にあるか(この間、LLM は CUDA を隠して CPU だけで動く)。"""
        return bool(self._gpu_claimed)

    def gpu_pending(self) -> bool:
        """GPU を使う仕事が、走っているか順番を待っているか(待っている間も、LLM を GPU 版に戻して行き来させない)。"""
        return self.gpu_busy() or any(j.status == "queued" and self._is_gpu(j) for j in list(self.jobs.values()))

    def running(self):
        """割り当て済みで終わっていないジョブ(準備中と実行中)。始めた順。"""
        return [self.jobs[jid] for jid in list(self._tasks) if jid in self.jobs]

    def lane_status(self) -> dict:
        """レーンごとの、走っているジョブと順番待ちの数(画面の状態バー用)。"""
        lanes = {(h.component or CPU_LANE): {"running": [], "queued": 0, "running_jobs": []} for h in self.handlers.values()}
        for j in list(self.jobs.values()):
            lane = lanes.setdefault(j.lane or CPU_LANE, {"running": [], "queued": 0, "running_jobs": []})
            if j.id in self._tasks:
                lane["running"].append(j.id)
                lane["running_jobs"].append({"id": j.id, "tab": j.tab, "kind": j.kind, "status": j.status,
                                             "progress": j.progress, "message": j.message})
            elif j.status == "queued":
                lane["queued"] += 1
        return lanes

    # ---- 受付 ----

    def submit(self, tab: str, kind: str, params: dict) -> Job:
        handler = self.handlers.get(kind)
        if handler is None:
            raise ValueError(f"未対応のジョブの種類です: {kind}")
        comps = getattr(self.ctx.sched, "comps", None)
        if handler.component and isinstance(comps, dict) and handler.component not in comps:
            # studio.toml で無効にしたエンジンのジョブは受け付けない(受け付けると、載せる段で KeyError になる)
            label = COMPONENT_NAMES.get(handler.component, handler.component)
            raise ValueError(f"{label}のエンジンは無効になっているため使えません(studio.toml の [components.{handler.component}] の enabled)")
        job = Job(id=uuid.uuid4().hex[:12], tab=tab, kind=kind, params=handler.normalize(kind, params, self.ctx.ledger),
                  lane=handler.component or CPU_LANE)
        self.jobs[job.id] = job
        self._trim()
        self.wake()
        return job

    def _trim(self) -> None:
        for jid in [j.id for j in self.jobs.values() if j.status in TERMINAL][:max(0, len(self.jobs) - KEEP_JOBS)]:
            del self.jobs[jid]

    def get(self, job_id: str) -> Optional[Job]:
        return self.jobs.get(job_id)

    def list(self, tab: str = None, limit: int = 50) -> list:
        """新しい順。メモリにあるものを優先し、足りなければ台帳(過去のジョブ)で埋める。"""
        mem = sorted((j for j in self.jobs.values() if not tab or j.tab == tab), key=lambda j: j.created, reverse=True)
        out = [j.to_dict() for j in mem[:limit]]
        if len(out) < limit:
            seen = {d["id"] for d in out}
            out += [d for d in self.ctx.ledger.list_jobs(tab, limit) if d["id"] not in seen][:limit - len(out)]
        return out

    async def cancel(self, job_id: str) -> Optional[Job]:
        job = self.jobs.get(job_id)
        if job is None or job.status in TERMINAL:
            return job
        if job.status == "queued":
            self._finish(job, "cancelled", message="中止しました")
            self.wake()          # 空き待ちのジョブが消えると、後ろの仕事が進められるかもしれない
            return job
        job.cancel_requested = True
        job.message = "中止しています"
        if job.status == "running":
            try:
                await self.handlers[job.kind].cancel(job, self.ctx)
            except Exception:  # noqa: BLE001  中止の失敗で API を落とさない(ハンドラの監視ループが再送する)
                log.exception("中止の送信に失敗")
        return job

    # ---- 割り当て ----

    async def _dispatch_loop(self) -> None:
        while not self._stopping:
            self._wake.clear()
            try:
                self._dispatch()
            except Exception:  # noqa: BLE001  割り当ての失敗で、走っているジョブまで止めない
                log.exception("ジョブの割り当てに失敗")
            try:
                async with asyncio.timeout(DISPATCH_POLL_S):      # wait_for は、通知と同時の中止(stop)を握りつぶすことがある(3.11)
                    await self._wake.wait()
            except TimeoutError:
                pass

    def _dispatch(self) -> None:
        """受け付けた順に見て、始められるものから始める(後ろのジョブが、空いているレーンで先に走ってよい)。

        始める条件: そのレーンが空いていて(エンジンごとに 1 つ、CPU は cpu_slots 本)、GPU のエンジンは待たずに載せられること。
        GPU の空き待ちのジョブがあれば、それより後ろの仕事は、そのジョブが降ろしたいエンジンに入れない
        (後から来た仕事に追い越され続けないように)。すでに載っていて、降ろされないエンジンの仕事は、そのまま始めてよい。
        """
        plan_of = getattr(self.ctx.sched, "plan", None)
        load = Counter(self.jobs[jid].lane for jid in self._tasks if jid in self.jobs)
        blocked = set().union(*self._reserved.values())       # 載せている最中のジョブが降ろすエンジン
        waiting = False                                       # GPU の空きを待っているジョブが、前に居る
        for job in list(self.jobs.values()):
            handler = self.handlers.get(job.kind)
            if job.status != "queued" or handler is None:
                continue
            if load[job.lane] >= (self.cpu_slots if job.lane == CPU_LANE else 1):
                self._wait(job, WAIT_ORDER)
                continue
            plan = None
            if plan_of is not None and handler.component and handler.gpu:
                try:
                    plan = plan_of(handler.component)
                except Exception:  # noqa: BLE001  調べられなくても始める(ensure が、分かる言葉で失敗させる)
                    log.exception("載せる見通しを調べられません: %s", handler.component)
                if plan is not None and plan.action == "wait":
                    self._wait(job, plan.reason)
                    blocked |= plan.needs
                    waiting = True
                    continue
                if plan is not None and (handler.component in blocked or (waiting and plan.action != "ready")):
                    self._wait(job, WAIT_ORDER)
                    continue
            if plan is not None:
                blocked |= set(plan.victims)
            self._start(job, handler, plan)
            load[job.lane] += 1

    @staticmethod
    def _wait(job: Job, reason: str) -> None:
        job.wait_reason = job.message = reason           # 画面は message を出すので、待ちの理由もそこに写す

    def _start(self, job: Job, handler: Handler, plan) -> None:
        job.status, job.message, job.wait_reason = "preparing", WAIT_PREPARE, WAIT_PREPARE
        job.started = time.time()
        if handler.component and handler.gpu:
            mark = getattr(self.ctx.sched, "mark_busy", None)
            if mark is not None:
                mark(handler.component)               # 仕事中のエンジンは降ろされず、利用枠も押さえたままになる
        if plan is not None and plan.victims:
            self._reserved[job.id] = set(plan.victims)
        self._tasks[job.id] = asyncio.create_task(self._execute(job, handler), name=f"job-{job.id}")
        self.current = job

    def _finish(self, job: Job, status: str, message: str, error: str = None) -> None:
        job.status, job.message, job.error, job.finished = status, message, error, time.time()
        job.wait_reason = None
        if status == "completed":
            job.progress = 1.0
        self.done_counter += 1
        try:
            handler = self.handlers.get(job.kind)
            self.ctx.ledger.save_job(job, handler.record(job.params) if handler is not None and handler.record else None)
        except Exception:  # noqa: BLE001
            log.exception("ジョブを台帳に保存できません")
        if self._finished_hooks and not self._stopping:
            asyncio.get_running_loop().call_soon(self._notify_finished, job)      # 後片づけ(_execute の finally)が済んでから呼ぶ

    async def _execute(self, job: Job, handler: Handler) -> None:
        try:
            if handler.prepare:       # LLM を使う下ごしらえは、GPU にエンジンを載せる前に済ませる
                await handler.prepare(job, self.ctx)
                if job.cancel_requested:
                    raise JobCancelled()
            if handler.gpu:
                self._gpu_claimed.add(job.id)
                if self.ctx.llm is not None:
                    await self.ctx.llm.release_before_gpu()
                if handler.component and str(self.ctx.free_cpu_engines or "").lower() != "never":
                    await self._free_cpu_helpers(job)
            retried = False
            while True:
                if handler.component:
                    await self._prepare(job, handler.component)
                    if job.cancel_requested:
                        raise JobCancelled()
                if self._reserved.pop(job.id, None):
                    self.wake()           # 載せ終わった: 降ろす予定で待たせていたエンジンの仕事も始められる
                job.status, job.message, job.wait_reason = "running", "生成を始めます", None
                try:
                    await self._run_watching(job, handler)
                    break
                except EngineDied as e:
                    # エンジンが途中で終了していた: 1 回だけ、起動し直して(次の ensure が起こす)やり直す。2 回目は普通に失敗にする
                    if retried or job.cancel_requested or handler.component not in RETRY_COMPONENTS:
                        raise
                    retried = True
                    log.warning("ジョブ %s: %s。エンジンを起動し直して、1 回だけやり直します", job.id, e.message)
                    job.log_tail, job.progress, job.remote_id = e.log_tail, 0.0, None
                    job.status, job.message, job.wait_reason = "preparing", "エンジンが終了していたので、起動し直してやり直します", WAIT_PREPARE
            self._finish(job, "completed", "完了しました")
        except JobCancelled:
            self._finish(job, "cancelled", "中止しました")
        except SwitchError as e:
            job.log_tail = e.log_tail
            self._finish(job, "failed", "失敗しました", e.message)
        except JobFailed as e:
            job.log_tail = e.log_tail
            self._finish(job, "failed", "失敗しました", e.message)
        except asyncio.CancelledError:
            self._finish(job, "cancelled", "中止しました(管理役を停止)")
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("ジョブ %s が失敗", job.id)
            self._finish(job, "failed", "失敗しました", f"{type(e).__name__}: {e}")
        finally:
            self._gpu_claimed.discard(job.id)
            self._reserved.pop(job.id, None)
            self._tasks.pop(job.id, None)
            if handler.component and handler.gpu:
                idle = getattr(self.ctx.sched, "mark_idle", None)
                if idle is not None:
                    idle(handler.component)
            if self.current is job:
                still = self.running()
                self.current = still[-1] if still else None
            self.wake()

    async def _run_watching(self, job: Job, handler: Handler) -> None:
        """handler.run を走らせる。失敗したとき(エンジンと通信できない・応答が途切れた、など)、そのエンジンのプロセスが走り始めてから
        終わっていたなら、EngineDied(「〜が終了していました(RAM 不足の可能性があります)」+ ログの末尾)に置き換える(停止扱いは scheduler がする)。
        中止は置き換えない。エンジンが生きていれば、元の失敗のまま。"""
        since = time.time()
        try:
            await handler.run(job, self.ctx)
        except (JobCancelled, asyncio.CancelledError, EngineDied):
            raise
        except Exception as e:
            died = await self._engine_died(job, handler.component, since, wait=transport_error(e))
            if died is None:
                raise
            raise died from e

    async def _engine_died(self, job: Job, component: Optional[str], since: float, wait: bool = False) -> Optional[EngineDied]:
        """エンジンのプロセスが since 以降に終わっていたら EngineDied を返す。wait(通信が途切れた)なら、終わったと分かるまで
        DEATH_GRACE_S まで待つ(中止が来たら待つのをやめる)。それ以外の失敗は、その場で 1 回だけ確かめる。"""
        check = getattr(self.ctx.sched, "engine_died", None)
        if not component or check is None:
            return None
        deadline = time.monotonic() + (DEATH_GRACE_S if wait else 0.0)
        while True:
            try:
                dead = check(component, since)
            except Exception:  # noqa: BLE001  調べられなければ、元の失敗のまま
                log.exception("エンジンの生存を確かめられません: %s", component)
                return None
            if dead:
                break
            if dead is None or job.cancel_requested or time.monotonic() >= deadline:     # None: 見張れるプロセスが無い(外部のエンジン)
                return None
            await asyncio.sleep(DEATH_POLL_S)
        comps = getattr(self.ctx.sched, "comps", None) or {}
        spec = getattr(comps.get(component), "spec", None)
        label = getattr(spec, "label", None) or COMPONENT_NAMES.get(component, component)
        tail = procman.log_tail(component, 40)
        return EngineDied(died_message(label, tail), tail)

    # ---- RAM の少ない PC: GPU の仕事の前に、待機中の CPU の手伝いを止める ----

    def _tts_job_running(self) -> bool:
        """読み上げを使うジョブ(ショート動画の音声の準備)が走っているか。"""
        return any(j.kind == "short.analyze" and j.status in ("preparing", "running") for j in self.running())

    async def _free_cpu_helpers(self, job: Job) -> list:
        """搭載 RAM が少ない(または always)とき、待機中の AivisSpeech(管理役が起動したもの・読み上げ中でない)と同梱 LLM(使用中でない)を止める。
        どちらも次に使うときに起動し直す。止めたものの名前を返す。止められなくてもジョブは続ける。"""
        if not should_free_cpu(self.ctx.free_cpu_engines, total_ram_bytes()):      # psutil は速いので、そのまま(待ちを挟むとジョブの始まる順が変わる)
            return []
        targets = []
        sched, tts, llm = self.ctx.sched, self.ctx.tts, self.ctx.llm
        aivis = (getattr(sched, "comps", None) or {}).get("aivis")
        if (aivis is not None and aivis.proc is not None and not aivis.external and aivis.state == "ready"
                and not (tts is not None and getattr(tts, "in_use", lambda: False)()) and not self._tts_job_running()):
            targets.append("aivis")
        if llm is not None and getattr(llm, "idle_stoppable", lambda: False)():
            targets.insert(0, "llm")      # LLM を先に(読み上げの停止を待つ間に chat が入ると、使用中の LLM を止めてしまう)
        if not targets:
            return []
        job.message = MSG_FREE_CPU
        log.info("RAM が少ないので、GPU の仕事の前に待機中の %s を止めます", "・".join({"aivis": "AivisSpeech", "llm": "同梱 LLM"}[t] for t in targets))
        stopped = []
        for name in targets:
            try:
                if name == "aivis":
                    op = sched.new_operation("stop", "aivis")
                    try:
                        await sched.stop("aivis", op)
                    finally:
                        op.done = True
                elif not llm.idle_stoppable():      # 確かめてから止めるまでの間に chat が始まっていたら、止めない
                    continue
                else:
                    await llm.stop()
                stopped.append(name)
            except Exception:  # noqa: BLE001  止められなくても、仕事は続ける
                log.exception("待機中の %s を止められません", name)
        return stopped

    async def _prepare(self, job: Job, component: str) -> None:
        """scheduler.ensure を走らせ、その経過(Operation の steps)をジョブの message に写す。"""
        op = self.ctx.sched.new_operation("ensure", component)
        task = asyncio.create_task(self.ctx.sched.ensure(component, op))

        def sync() -> None:
            job.steps = [s["msg"] for s in op.steps]
            if job.steps:
                job.message = job.steps[-1]
            job.wait_reason = getattr(op, "wait_reason", None) or WAIT_PREPARE

        try:
            while not task.done():
                await asyncio.wait({task}, timeout=self.step_poll_s)
                sync()
                if job.cancel_requested and getattr(op, "wait_reason", None) and not task.done():
                    task.cancel()         # GPU の空き待ちの間なら、止めても何も残らない
                    await asyncio.gather(task, return_exceptions=True)
                    raise JobCancelled()
            sync()
            task.result()
        except JobCancelled:
            raise
        except SwitchError as e:
            op.error, op.log_tail = e.message, e.log_tail
            op.add(f"失敗: {e.message}")
            raise
        except asyncio.CancelledError:
            task.cancel()
            raise
        except Exception as e:  # noqa: BLE001
            op.error = f"{type(e).__name__}: {e}"
            raise
        finally:
            op.done = True
