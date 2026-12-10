"""Bench of the print renderer (READY-1 R1-A, E4/E8): fixed kits of 20 tasks, one document or many at once, time and memory.

    python scripts/print_bench.py render KIT KIND [--variant N] [--out FILE.pdf]   one document, prints one JSON line
    python scripts/print_bench.py load  KIT N [--rounds 1] [--retry-window 180]    N requests at once through 2 «workers» x 3 heavy slots
    python scripts/print_bench.py cgroup                                            memory.peak / memory.current of this container (bytes)

KIT: ``fractions`` (fractions and roots), ``systems`` (systems with ``cases``), ``figures`` (task figures and long formulas),
``tall`` (every 4th task a formula taller than a KaTeX row; ``--tasks 40`` = the Э-2 document: 40 tasks, 10 tall formulas).
KIND: ``student`` | ``key``.  It never touches a database: the snapshot is built in memory, like the control fixture of the template.
Run it as the service user inside the built image (the same user, HOME and limits as on the server)."""
from __future__ import annotations

import argparse
import base64
import json
import multiprocessing
import os
import random
import re
import sys
import threading
import time
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _png(seed: int) -> str:
    from PIL import Image, ImageDraw

    rnd = random.Random(seed)
    image = Image.new("RGB", (640, 380), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    points = [(rnd.randint(40, 600), rnd.randint(40, 340)) for _ in range(3)]
    draw.polygon(points, outline=(16, 27, 53), fill=(220, 232, 245))
    for x, y in points:
        draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=(196, 28, 69))
    draw.line((20, 360, 620, 360), fill=(16, 27, 53), width=2)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _chain(*numbers: int) -> str:
    """A continued fraction 1/(n1 + 1/(n2 + ...)): as many storeys as numbers (tall formulas of the ``tall`` kit)."""
    out = str(numbers[-1])
    for number in reversed(numbers[:-1]):
        out = r"\cfrac{1}{%d + %s}" % (number, out)
    return out


def _tasks(kit: str, count: int = 20, seed: int = 0) -> list[dict]:
    """``seed`` 0: the fixed kit (the samples); another seed: other numbers - other formulas, so that the formula cache of a process does not help."""
    rnd = random.Random(2026 + seed * 7919)
    high = 9 if seed == 0 else 97
    tasks = []
    for i in range(count):
        n = i + 1
        a, b, c, d = (rnd.randint(2, high) for _ in range(4))
        task = {"task_id": f"{kit}-{n}", "skill_name": {"fractions": "Дроби и корни", "systems": "Системы уравнений", "figures": "Планиметрия", "tall": "Системы и многоэтажные дроби"}[kit]}
        if kit == "fractions":
            task.update(
                question_text="Вычислите значение выражения.",
                question_latex=rnd.choice([
                    rf"\frac{{{a}}}{{{b}}} + \frac{{{c}}}{{{d}}}",
                    rf"\sqrt{{{a * a + b * b}}} \cdot \frac{{{c}}}{{{d}}}",
                    rf"\left(\frac{{{a}}}{{x}}\right)^2 - \sqrt{{{b}x^2}}",
                    rf"\frac{{{a}x^2 - {b}}}{{{c}x + {d}}} = \frac{{1}}{{{a + b}}}",
                ]),
                correct_answer=f"{a}/{b}", correct_answer_latex=rf"\frac{{{a}}}{{{b}}}",
                answer_options=[f"{a}/{b}", f"{b}/{a}", f"{a + 1}/{b}", f"{a}/{b + 1}"],
                answer_options_latex=[rf"\frac{{{a}}}{{{b}}}", rf"\frac{{{b}}}{{{a}}}", rf"\frac{{{a + 1}}}{{{b}}}", rf"\frac{{{a}}}{{{b + 1}}}"],
            ) if n % 3 else task.update(
                question_text="Упростите выражение и запишите ответ.",
                question_latex=rf"\sqrt{{{a * a}x^4}} + \frac{{{b}}}{{{c}}}x^2",
                correct_answer=f"{a}x²", correct_answer_latex=rf"{a}x^2 + \frac{{{b}}}{{{c}}}x^2", distractor_meta=[],
            )
        elif kit == "tall":
            # READY-1 R1-A rev3 Э-2: every 4th task of a 40-task document carries a TALL formula (taller than a 128 px KaTeX row),
            # the others are short fractions (the neighbours that a tall formula spills into)
            if n % 4:
                question_latex = rf"\frac{{{a}}}{{{b}}} + \frac{{{c}}}{{{d}}}"
            else:
                question_latex = [
                    _chain(a, b, c, d, a, b, c),                             # a continued fraction, seven storeys: a bit taller than a row
                    _chain(a, b, c, d, a, b, c, d, a, b),                    # ten storeys: higher than 256 px
                    rf"\sqrt{{\frac{{{a}}}{{{b}}} + {_chain(c, d, a, b, c, d)}}}",
                    rf"\begin{{pmatrix}} \dfrac{{{a}}}{{{b}}} & \dfrac{{{c}}}{{{d}}} \\ \dfrac{{{b}}}{{{c}}} & \dfrac{{{d}}}{{{a}}} \\ \dfrac{{{a}}}{{{c}}} & \dfrac{{{b}}}{{{d}}} \\ \dfrac{{{c}}}{{{a}}} & \dfrac{{{d}}}{{{b}}} \end{{pmatrix}}",
                    r"\begin{pmatrix}" + r" \\ ".join(rf"\dfrac{{{a + k}}}{{{b + k}}} & \dfrac{{{c + k}}}{{{d + k}}}" for k in range(8)) + r"\end{pmatrix}",   # eight rows: higher than 256 px
                ][(n // 4) % 5]
            task.update(
                question_text="Решите задачу.",
                question_latex=question_latex,
                correct_answer=f"{a}/{b}", correct_answer_latex=rf"\frac{{{a}}}{{{b}}}",
                answer_options=[f"{a}/{b}", f"{b}/{a}", f"{a + 1}/{b}", f"{a}/{b + 1}"],
                answer_options_latex=[rf"\frac{{{a}}}{{{b}}}", rf"\frac{{{b}}}{{{a}}}", rf"\frac{{{a + 1}}}{{{b}}}", rf"\frac{{{a}}}{{{b + 1}}}"],
            )
        elif kit == "systems":
            task.update(
                question_text="Решите систему уравнений.",
                question_latex=rnd.choice([
                    rf"\begin{{cases}} {a}x + {b}y = {c * 3} \\ x - {d}y = {a} \end{{cases}}",
                    rf"\begin{{cases}} x^2 + y^2 = {a * a + b * b} \\ x - y = {b - a} \\ \frac{{x}}{{y}} > 0 \end{{cases}}",
                    rf"\begin{{cases}} \frac{{{a}}}{{x}} + \frac{{{b}}}{{y}} = {c} \\ {d}x - y = 1 \end{{cases}}",
                ]),
                correct_answer=f"({a}; {b})", correct_answer_latex=rf"\left({a};\ {b}\right)",
                answer_options=[f"({a}; {b})", f"({b}; {a})", f"({a}; -{b})", f"(-{a}; {b})"],
                answer_options_latex=[rf"({a};\ {b})", rf"({b};\ {a})", rf"({a};\ -{b})", rf"(-{a};\ {b})"],
            ) if n % 4 else task.update(
                question_text="Найдите все решения системы.",
                question_latex=rf"\begin{{cases}} {a}x - {b}y = {c} \\ {d}x + y = {a} \end{{cases}}",
                correct_answer=f"({a}; {b})", correct_answer_latex=rf"\left({a};\ {b}\right)", distractor_meta=[],
            )
        else:
            terms = " + ".join(rf"\frac{{{k}}}{{{k + a}}}" for k in range(1, 9 + (n % 4)))
            task.update(
                question_text="Найдите значение выражения; рисунок к задаче приведён ниже." if n % 2 else "Вычислите.",
                question_latex=terms + rf" = \frac{{{a}}}{{{b}}}",
                correct_answer=f"{a}/{b}", correct_answer_latex=rf"\frac{{{a}}}{{{b}}}",
                answer_options=[f"{a}/{b}", f"{b}/{a}", f"{a + 1}/{b}", f"{a}/{b + 1}"],
                answer_options_latex=[rf"\frac{{{a}}}{{{b}}}", rf"\frac{{{b}}}{{{a}}}", rf"\frac{{{a + 1}}}{{{b}}}", rf"\frac{{{a}}}{{{b + 1}}}"],
            )
            if n % 2:
                task["question_image"] = {"content_type": "image/png", "data_base64": _png(n), "sha256": f"bench{n}"}
        tasks.append(task)
    return tasks


def snapshot(kit: str, tasks: int = 20, seed: int = 0) -> dict:
    from src.domain.print_package import build_default_print_layout, build_print_snapshot

    variants = [{"variant_number": v, "tasks": [dict(t, task_id=f"{t['task_id']}-v{v}") for t in _tasks(kit, tasks, seed + v - 1)]} for v in (1, 2)]
    built = build_print_snapshot(
        exam_id=f"bench-{kit}", title="Контрольная работа", subject="Математика", group_name="Математика-9", class_level=9,
        lesson_id="bench-lesson", lesson_date="2026-12-10", total_time_minutes=45, variants=variants, layout=build_default_print_layout(variants),
    )
    if kit == "figures":     # a snapshot gets the figure from the figures service AFTER it is built (the route embeds it): same here
        for variant in built["variants"]:
            for index, task in enumerate(variant["tasks"], 1):
                if index % 2:
                    task["question_image"] = {"content_type": "image/png", "data_base64": _png(index + 31 * variant["variant_number"]), "sha256": f"bench{index}"}
    return built


def _pages(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page(?![s\w])", pdf))


def render_one(kit: str, kind: str, variant: int = 1, out: str | None = None, snap: dict | None = None, tasks: int = 20) -> dict:
    from src.domain import print_pdf

    snap = snap or snapshot(kit, tasks)
    started = time.perf_counter()
    cacheable = None
    if hasattr(print_pdf, "render_print_pdf"):
        result = print_pdf.render_print_pdf(snap, variant, key=kind == "key")
        pdf, cacheable = result.pdf, result.cacheable
    else:
        pdf = (print_pdf.render_teacher_key_pdf if kind == "key" else print_pdf.render_student_exam_pdf)(snap, variant)
    seconds = time.perf_counter() - started
    if out:
        Path(out).write_bytes(pdf)
    return {"kit": kit, "kind": kind, "variant": variant, "seconds": round(seconds, 2), "bytes": len(pdf), "pages": _pages(pdf), "cacheable": cacheable}


class AnonSampler:
    """Peak of the container's anonymous memory (processes' own memory, no page cache) sampled every 40 ms, in MB."""

    def __init__(self) -> None:
        self.peak = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _read(self) -> int:
        try:
            for line in Path("/sys/fs/cgroup/memory.stat").read_text().splitlines():
                if line.startswith("anon "):
                    return int(line.split()[1])
        except (OSError, ValueError):
            pass
        return 0

    def _run(self) -> None:
        while not self._stop.is_set():
            self.peak = max(self.peak, self._read())
            time.sleep(0.04)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    @property
    def peak_mb(self) -> float:
        return round(self.peak / 1048576, 1)


def cgroup() -> dict:
    out = {}
    for name in ("memory.peak", "memory.current"):
        try:
            out[name] = int(Path("/sys/fs/cgroup", name).read_text())
        except (OSError, ValueError):
            out[name] = None
    return out


# ── N requests at once, as the server takes them: 2 workers, 3 heavy slots each, the screen repeats a 503 (Retry-After) up to the window ──

def _worker(index: int, jobs: list, kit: str, retry_window: float, queue) -> None:
    from src.domain import print_pdf, print_runtime

    slots = threading.Semaphore(3)
    snaps = {}

    def one(job):
        job_id, started_offset, variant, kind = job
        t0 = time.monotonic()
        refused = 0
        while True:
            if not slots.acquire(blocking=False):       # heavy slots: 503, Retry-After 10
                refused += 1
                if time.monotonic() - t0 + 10 > retry_window:
                    queue.put({"job": job_id, "worker": index, "status": "gave-up", "seconds": round(time.monotonic() - t0, 1), "refused": refused})
                    return
                time.sleep(10)
                continue
            try:
                try:
                    snap = snaps.setdefault(job_id, snapshot(kit, seed=100 + job_id * 2))     # every request: its own exam (its own formulas)
                    result = print_pdf.render_print_pdf(snap, variant, key=kind == "key")
                    queue.put({"job": job_id, "worker": index, "status": "ok", "seconds": round(time.monotonic() - t0, 1), "refused": refused,
                               "variant": variant, "kind": kind, "cacheable": result.cacheable})
                    return
                except print_runtime.PrintBusy:         # the browser lock: 503, Retry-After 5
                    refused += 1
                    if time.monotonic() - t0 + 5 > retry_window:
                        queue.put({"job": job_id, "worker": index, "status": "gave-up", "seconds": round(time.monotonic() - t0, 1), "refused": refused})
                        return
            finally:
                slots.release()
            time.sleep(5)

    threads = [threading.Thread(target=one, args=(job,), daemon=True) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=retry_window + 120)


def load(kit: str, n: int, retry_window: float) -> list[dict]:
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    # different documents: variant 1/2 x student/key (n > 4 repeats them: the cache is off in this bench, every request draws)
    kinds = [(v, k) for v in (1, 2) for k in ("student", "key")]
    jobs = [[], []]
    for i in range(n):
        v, k = kinds[i % len(kinds)]
        jobs[i % 2].append((i, 0, v, k))
    procs = [ctx.Process(target=_worker, args=(w, jobs[w], kit, retry_window, queue), daemon=True) for w in (0, 1)]
    for proc in procs:
        proc.start()
    results = []
    deadline = time.monotonic() + retry_window + 150
    while len(results) < n and time.monotonic() < deadline:
        try:
            results.append(queue.get(timeout=2))
        except Exception:  # noqa: BLE001
            continue
    for proc in procs:
        proc.join(timeout=5)
    return sorted(results, key=lambda r: r["job"])


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render")
    r.add_argument("kit"); r.add_argument("kind"); r.add_argument("--variant", type=int, default=1); r.add_argument("--out"); r.add_argument("--tasks", type=int, default=20)
    l = sub.add_parser("load")
    l.add_argument("kit"); l.add_argument("n", type=int); l.add_argument("--retry-window", type=float, default=180.0)
    sub.add_parser("cgroup")
    args = parser.parse_args()
    if args.cmd == "render":
        before = cgroup()
        with AnonSampler() as sampler:
            row = render_one(args.kit, args.kind, args.variant, args.out, tasks=args.tasks)
        row["anon_peak_mb"] = sampler.peak_mb
        after = cgroup()
        row["cgroup_peak_mb"] = round((after["memory.peak"] or 0) / 1048576, 1) if after["memory.peak"] is not None else None
        print(json.dumps(row))
    elif args.cmd == "load":
        with AnonSampler() as sampler:
            rows = load(args.kit, args.n, args.retry_window)
        for row in rows:
            print(json.dumps(row))
        print(json.dumps({"anon_peak_mb": sampler.peak_mb, **cgroup()}))
    else:
        print(json.dumps(cgroup()))


if __name__ == "__main__":
    main()
