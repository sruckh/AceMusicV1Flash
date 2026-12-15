"""Tiny protocol peer. No model, GPU, network or ACE runtime needed."""

import json
import sys
from pathlib import Path

root = Path(sys.argv[1]) / "versions"
abc = "X:1\nM:4/4\nK:C\nC D E F |"


def send(**fields):
    print(json.dumps(dict(version=1, **fields)), flush=True)


def complete(spec, paused=False):
    job = root / spec["id"]
    job.mkdir(exist_ok=True)
    file = f"compute-{spec['attempt']}.npz"
    if spec.get("checkpoint"):
        assert (job / spec["checkpoint"]).read_bytes() == b"cursor"
    options = spec["options"]
    assert options["abc"]
    events: list[tuple[str, dict]] = [
        ("started", {}),
        ("progress", dict(data={"event": "abc_final", "text": options.get("score") or abc})),
        ("progress", dict(data=dict(event="generation_progress", stage="music", current=1, total=2))),
    ]
    if options["caption"] == "normal":
        events.pop(1)  # Normally ACE stores the final score only in checkpoint metadata.
    pcm = job / "audio.f32"
    pcm.touch()
    if options["music"]:
        start = pcm.stat().st_size // 8
        with pcm.open("ab") as f:
            f.write(bytes(80))
        events.append(
            ("progress", dict(data=dict(event="audio", start=start, end=start + 10, sample_rate=48000)))
        )
    status = "paused" if paused else "complete"
    (job / file).write_bytes(b"cursor")
    events.extend(
        [
            ("checkpoint", dict(file=file, samples=pcm.stat().st_size // 8, status=status)),
            ("finished", dict(outcome=status)),
        ]
    )
    for i, (kind, fields) in enumerate(events, 1):
        send(kind=kind, job=job.name, sequence=i, attempt=spec["attempt"], **fields)
    send(kind="idle")


spec = {}
for line in sys.stdin:
    message = json.loads(line)
    assert message["version"] == 1
    op, data = message["op"], message["data"]
    response = {}
    if op == "hello":
        response = {"protocol": 1, "info": {"readiness": "ready"}}
    elif op == "normalize":
        if data["score"] and "K:" not in data["score"]:
            send(request=message["request"], error="bad score", error_type="invalid")
            continue
        data.setdefault("seed", 10)
        response = {"options": data}
    elif op == "start":
        spec = data["jobs"][0]
        if spec["options"]["caption"] != "wait" or spec.get("checkpoint"):
            complete(spec)
    elif op == "cancel":
        complete(spec, True)
    elif op == "score":
        assert (root / data["id"] / data["checkpoint"]).exists()
        response = {"abc": abc, "source": "song"}
    elif op == "export":
        (root / data["id"] / data["file"]).write_bytes(b"encoded")
    elif op == "retake":
        src = data["source"]
        assert (root / src["id"] / src["checkpoint"]).read_bytes() == b"cursor"
        (root / data["id"] / "copy.npz").write_bytes(b"cursor")
        response = dict(options=dict(src["options"], seed=data["seed"]), checkpoint="copy.npz")
    else:
        raise ValueError(op)
    send(request=message["request"], result=response)
