"""raw/ 의 녹음 중 일부를 평가용으로 무작위로 고른다 (녹음 단위, 조각 단위가 아님).

  python pick_eval.py --raw raw --frac 0.3 --seed 42      # -> "이름1,이름2,이름3,이름4"

- 녹음 통째로 나눈다: 같은 녹음의 조각이 학습과 평가에 섞이면 점수가 실제보다 좋게 나온다.
- seed 가 같고 raw/ 가 같으면 항상 같은 녹음을 고른다 -> 설정을 바꾼 두 실험을 같은 시험지로 비교할 수 있다.
  다른 시험지로 다시 보고 싶으면 seed 를 바꾼다. 정답지를 추가하면 목록이 바뀌므로 고르는 결과도 바뀐다.
- 이름은 run_all.sh 와 같은 규칙: <이름>.txt / <이름>.answer.txt / <이름>_answer.txt, 같은 이름의 오디오가 있어야 함.
"""
import argparse
import random
import sys
from pathlib import Path


def recording_names(raw: Path) -> list[str]:
    names = set()
    for txt in raw.glob("*.txt"):
        name = txt.name.removesuffix(".txt").removesuffix(".answer").removesuffix("_answer")
        if any(p.suffix.lower() != ".txt" for p in raw.glob(f"{glob_escape(name)}.*")):
            names.add(name)
    return sorted(names)


def glob_escape(s: str) -> str:
    return "".join(f"[{c}]" if c in "*?[" else c for c in s)


def pick(names: list[str], frac: float, seed: int) -> list[str]:
    """녹음 frac 비율(반올림, 최소 1개, 학습용으로 최소 1개는 남김)을 seed 로 고른다. 결과는 이름순."""
    if len(names) < 2:
        raise ValueError(f"녹음이 {len(names)}개라 학습/평가로 나눌 수 없음 (2개 이상 필요)")
    k = min(len(names) - 1, max(1, round(len(names) * frac)))
    return sorted(random.Random(seed).sample(sorted(names), k))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default="raw")
    ap.add_argument("--frac", type=float, default=0.3)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    names = recording_names(Path(args.raw))
    try:
        chosen = pick(names, args.frac, args.seed)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    if any("," in n for n in chosen):
        print(f"녹음 이름에 쉼표가 있어 목록으로 넘길 수 없음: {[n for n in chosen if ',' in n]}", file=sys.stderr)
        return 1
    print(f"평가 녹음 {len(chosen)}/{len(names)}개 (seed={args.seed}): {', '.join(chosen)}", file=sys.stderr)
    print(",".join(chosen))
    return 0


if __name__ == "__main__":
    sys.exit(main())
