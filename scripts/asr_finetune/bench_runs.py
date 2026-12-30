"""실험 폴더들의 stage1/stage2 점수를 한 표로 비교한다.

  python bench_runs.py out/exp_base out/exp_terms

CER 은 용어 목록과 상관없이 같은 잣대다 (새 목록은 변형을 추가하지 않으므로 표기 통일이 같음).
용어 인식률은 실험마다 같은 목록(eval_glossary)으로 셌을 때만 비교할 수 있다 -> 다르면 경고.
CER·용어 모두 같은 평가 녹음(eval_sources)일 때만 비교할 수 있다 -> 다르면 경고.
"""
import json
import sys
from pathlib import Path


def fmt(x, d: int = 4) -> str:
    if x is None:
        return "-"
    return f"{x:.{d}f}" if isinstance(x, float) else str(x)


def load(run_dir: str) -> list[tuple[str, dict | None]]:
    rows = []
    for stage in ("stage1", "stage2"):
        p = Path(run_dir) / stage / "best" / "result.json"
        rows.append((f"{run_dir}/{stage}", json.loads(p.read_text()) if p.exists() else None))
    return rows


def table(run_dirs: list[str]) -> str:
    lines = [f"{'실험/단계':28} {'CER원본':>8} {'CER학습':>8} {'역할CER':>8} {'용어원본':>8} {'용어학습':>8} {'용어수':>6} "
             f"{'seed':>5}  학습 목록"]
    eval_lists, eval_sets = set(), set()
    for d in run_dirs:
        for name, r in load(d):
            if r is None:
                lines.append(f"{name:28} (result.json 없음)")
                continue
            eval_lists.add(str(r.get("eval_glossary")))
            eval_sets.add(str(r.get("eval_sources")))
            lines.append(f"{name:28} {fmt(r.get('baseline_cer')):>8} {fmt(r.get('finetuned_cer')):>8} "
                         f"{fmt(r.get('finetuned_role_cer')):>8} {fmt(r.get('baseline_term_recall'), 3):>8} "
                         f"{fmt(r.get('finetuned_term_recall'), 3):>8} {fmt(r.get('term_count')):>6} "
                         f"{fmt(r.get('seed')):>5}  "
                         f"{r.get('glossary', '-')}")
    if len(eval_sets) == 1:
        lines.append(f"평가 녹음: {next(iter(eval_sets))}")
    elif eval_sets:
        lines.append(f"!!! 평가 녹음이 실험마다 다름 -> 점수를 서로 비교하지 마세요: {sorted(eval_sets)}")
    if len(eval_lists) > 1:
        lines.append(f"!!! 용어 인식률을 센 목록이 실험마다 다름 -> 용어 숫자는 비교하지 마세요: {sorted(eval_lists)}")
    return "\n".join(lines)


if __name__ == "__main__":
    print(table(sys.argv[1:] or ["out/exp_base", "out/exp_terms"]))
