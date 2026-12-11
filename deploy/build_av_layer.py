"""Publish the PyAV layer (decodes Telegram OGG Opus voice notes to WAV inside the Lambda).

Supply chain: av 19.0.2 from PyPI (github.com/PyAV-Org/PyAV, links back via pyproject name "av"),
first release 2013, no dependencies, published 2026-10-21. The wheel is downloaded by hand into its own
empty folder and must match PyPI's SHA-256 below; it is never imported or run on the build PC.

Usage: AWS_PROFILE=invariant python deploy/build_av_layer.py <path to av-19.0.2-cp312-abi3-manylinux_2_28_aarch64.whl>
Writes the layer version ARN to ~/.pakka/av-layer-arn.txt (deploy.py attaches it).
"""
import hashlib
import io
import sys
import zipfile
from pathlib import Path

import boto3

WHEEL = "av-19.0.2-cp312-abi3-manylinux_2_28_aarch64.whl"
SHA256 = "04c8e412642c652cb2b1997a9cb2114546ee7d894600c631f4be8ceb26a0d0d2"
OUT = Path.home() / ".pakka" / "av-layer-arn.txt"


def main() -> int:
    whl = Path(sys.argv[1])
    data = whl.read_bytes()
    if whl.name != WHEEL or hashlib.sha256(data).hexdigest() != SHA256:
        print("wheel name or SHA-256 does not match the pinned PyPI release; refusing")
        return 1
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            if info.is_dir() or ".dist-info/" in info.filename:
                continue
            zi = zipfile.ZipInfo("python/" + info.filename, info.date_time)
            zi.external_attr = info.external_attr  # keep .so permissions
            zi.compress_type = zipfile.ZIP_DEFLATED
            dst.writestr(zi, src.read(info))
    blob = buf.getvalue()
    print(f"layer zip {len(blob) / 1e6:.1f} MB")
    lam = boto3.client("lambda", region_name="ap-southeast-2")
    r = lam.publish_layer_version(LayerName="pakka-pyav", Description="PyAV 19.0.2 (pinned, sha256-checked)",
                                  Content={"ZipFile": blob}, CompatibleRuntimes=["python3.13"],
                                  CompatibleArchitectures=["arm64"])
    OUT.write_text(r["LayerVersionArn"], encoding="utf-8")
    print("published", r["LayerVersionArn"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
