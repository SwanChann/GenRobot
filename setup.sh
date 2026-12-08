#!/usr/bin/env bash
# Bootstrap the local Ubuntu x86_64 runtime with Ubuntu packages and pinned vendor images.
set -euo pipefail
with_pose=0
case "$#:${1:-}" in
    0:) ;;
    1:--with-finger-pose) with_pose=1 ;;
    *) echo '用法: ./setup.sh [--with-finger-pose]' >&2; exit 2 ;;
esac
cd -- "$(dirname -- "$0")"
project_dir=$PWD
runtime=$PWD/.runtime
mkdir -p "$runtime/tools" "$runtime/stack"
exec 9>"$runtime/setup.lock"
flock 9
bwrap --help | rg -- '--tmp-overlay' >/dev/null || { echo '需要支持 --tmp-overlay 的 bubblewrap' >&2; exit 1; }
if [[ ! -x "$runtime/tools/usr/bin/skopeo" || ! -x "$runtime/tools/usr/bin/umoci" || ! -f "$runtime/tools/etc/containers/policy.json" ]]; then
    (
        cd "$runtime/tools"
        apt-get download skopeo umoci golang-github-containers-common
        for deb in *.deb; do dpkg-deb -x "$deb" .; done
    )
fi

vendor=$runtime/stack/vendor
revision=2c5cf8c64d582ab036b61effbe9704f2172dd104
if [[ ! -d "$vendor/.git" ]]; then
    mkdir -p "$vendor"
    git -C "$vendor" init -q
fi
if ! git -C "$vendor" cat-file -e "$revision^{commit}" 2>/dev/null; then
    git -C "$vendor" fetch --depth 1 https://github.com/genrobot-ai/das-ego-stack.git "$revision"
fi
git -C "$vendor" checkout -q --detach "$revision"
wheel=$vendor/delivery_pipeline-1.0.4-py3-none-any.whl
echo "be7f174bccc620d67bb48b72a2dbea8afc0e6ccec88e4956b3f584412887e99e  $wheel" | sha256sum -c -
[[ -x .venv/bin/python ]] || uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r pipeline/requirements.txt "$wheel"
if ((with_pose)); then
    uv pip install --python .venv/bin/python numpy==2.2.6 scipy==1.15.3
fi

tmpdir=$(mktemp -d "$runtime/setup-XXXXXXXX")
trap 'rm -rf -- "$tmpdir"' EXIT
.venv/bin/python - "$with_pose" <<'PY' > "$tmpdir/images"
import json, sys
for name, (tag, digest) in json.load(open("pipeline/images.json")).items():
    if name == "pose6d" and sys.argv[1] == "0":
        continue
    print(name, tag.split(":")[0], digest)
PY
while read -r step repo digest; do
    bundle=$runtime/$step
    if [[ -f "$bundle/.source-digest" && "$(<"$bundle/.source-digest")" == "$digest" && -f "$bundle/umoci.json" ]]; then
        continue
    fi
    "$runtime/tools/usr/bin/skopeo" --policy "$runtime/tools/etc/containers/policy.json" copy --retry-times 3 \
        "docker://imagepublic.genrobotai.com/genrobot/$repo@$digest" "oci:$runtime/oci:$step"
    if [[ -f "$bundle/umoci.json" ]]; then
        # skopeo can convert the registry manifest to OCI. Verify an existing unpack against that OCI descriptor.
        .venv/bin/python - "$runtime/oci/index.json" "$bundle/umoci.json" "$step" <<'PY'
import json, sys
index = json.load(open(sys.argv[1]))["manifests"]
unpacked = json.load(open(sys.argv[2]))["from_descriptor_path"]["descriptor_walk"][0]["digest"]
expected = next(m["digest"] for m in index if m["annotations"]["org.opencontainers.image.ref.name"] == sys.argv[3])
if unpacked != expected:
    sys.exit(f"{sys.argv[3]} 镜像版本不匹配，请将旧 bundle 移出 .runtime 后重试")
PY
    else
        "$runtime/tools/usr/bin/umoci" unpack --rootless --image "$runtime/oci:$step" "$tmpdir/$step"
        mv -T "$tmpdir/$step" "$bundle"
    fi
    echo "$digest" > "$bundle/.source-digest"
done < "$tmpdir/images"
echo "本机运行环境已就绪：$project_dir/postprocess.sh"
