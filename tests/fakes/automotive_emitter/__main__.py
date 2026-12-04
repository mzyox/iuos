"""Run the isolated deterministic adapter or export a reproducible event trace."""

import argparse
import json
from pathlib import Path
from threading import Event

from .model import AutomotiveEmitter, CASES
from ..southbound import adapter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=CASES, default="normal_shift")
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--units", type=int, default=2)
    parser.add_argument("--seconds", type=int, default=0, help="integer seconds to advance before serving or exporting")
    parser.add_argument("--output", type=Path, help="write a JSON trace and exit")
    args = parser.parse_args()
    if args.seconds < 0:
        parser.error("--seconds must be nonnegative")
    options = dict(seed=args.seed, scenario=args.scenario, units=args.units)
    if args.output:
        emitter = AutomotiveEmitter(**options)
        if args.seconds:
            emitter.advance(args.seconds)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        data = dict(seed=args.seed, scenario=args.scenario, snapshot=emitter.state, events=emitter.history,
                    transmission=emitter.transmission())
        args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        return
    with adapter(legacy=False,**options) as peer:
        if args.seconds:
            peer.advance(args.seconds)
            from copy import deepcopy
            peer.original = deepcopy(peer.state)
            with peer.db:
                peer.save()
        print(peer.url,flush=True)
        try:
            Event().wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
