"""Markdown comparison report renderer for head-to-head S2S & Lane 1 vs. Lane 2 benchmarks."""

from __future__ import annotations

from pax_pipecat.benchmarks.models import BenchmarkRunReport


def _fmt(val: float | None, suffix: str = " ms") -> str:
    if val is None:
        return "—"
    return f"{val:.2f}{suffix}"


def render_markdown_comparison(reports: list[BenchmarkRunReport]) -> str:
    """Render an apples-to-apples Markdown table comparing S2S providers & hardware configs."""
    lines = [
        "# Pax Lane 2 Soft Real-Time Benchmark Comparison",
        "",
        "| Run ID | Lane | Provider | Model | Config / Quant | Control P95 (≤10 ms) | Server Overhead P95 (≤20 ms) | Barge-In Flush P95 (≤200 ms) | EOT→Audio P50/P95 (≤600/1000 ms) | Vision FPS (≥1) | Sync Blocks (=0) | Peak VRAM | $/min | Status |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        eot_pair = f"{_fmt(r.eot_to_audio_ms.p50, '')} / {_fmt(r.eot_to_audio_ms.p95, '')} ms"
        if r.eot_to_audio_ms.p50 is None and r.eot_to_audio_ms.p95 is None:
            eot_pair = "—"
        vram_str = (
            ", ".join(f"{k}:{v:.0f}MB" for k, v in sorted(r.peak_vram_mb_by_gpu.items()))
            if r.peak_vram_mb_by_gpu
            else "—"
        )
        status = "PASS" if r.all_evaluated_targets_passed() else "CHECK"
        lines.append(
            f"| `{r.run_id}` | {r.lane} | `{r.provider_id}` | `{r.model}` | {r.eval_config} ({r.quantization}) "
            f"| {_fmt(r.control_event_ms.p95)} | {_fmt(r.orchestration_overhead_ms.p95)} "
            f"| {_fmt(r.barge_in_local_flush_ms.p95)} | {eot_pair} "
            f"| {_fmt(r.visual_fps_avg, ' FPS')} | {r.speech_blocked_count} "
            f"| {vram_str} | ${r.cost_per_session_minute_usd:.4f} | **{status}** |"
        )

    lines.append("")
    lines.append("## Target Check Breakdown")
    for r in reports:
        lines.append(f"\n### `{r.provider_id}` — `{r.model}` ({r.eval_config})")
        for chk in r.target_checks:
            badge = "PASS" if chk.passed is True else ("FAIL" if chk.passed is False else "PENDING (GPU/LIVE)")
            obs = f"{chk.observed}" if chk.observed is not None else "n/a"
            stretch = f" · stretch={chk.stretch_target} ({'MET' if chk.stretch_met else 'not met'})" if chk.stretch_target is not None and chk.observed is not None else ""
            lines.append(f"- **{chk.metric}**: observed=`{obs}` vs target=`{chk.target}` → **{badge}**{stretch}")
        for note in r.notes:
            lines.append(f"  - _{note}_")
    lines.append("")
    return "\n".join(lines)
