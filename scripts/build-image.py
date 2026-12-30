#!/usr/bin/env python3
"""将本地后端与前端静态资源直接打包为 x86 (linux/amd64) Docker 镜像 tar（无需 Docker 守护进程）。

同时兼容两种 `docker save` 归档格式：
1. Docker 25+ / BuildKit / containerd OCI 混合归档（含 `oci-layout`、`index.json`、`manifest.json`、`blobs/sha256/*`，层为 `tar+gzip`）
2. 传统 Docker v1.2 归档（含 `<id>/layer.tar`、`manifest.json`、`repositories`）

对于 OCI 混合归档，若检测到基础镜像中已有单独负责填充 `--target-dir`（如 `app/backend`）的应用代码层，
默认直接干净替换该层（彻底剔除旧版残留的 `static.orig`、`__pycache__` 等冗余文件，不叠加垃圾层）。

用法：
    python scripts/build-image.py \
        --base "C:/Users/cctop/Downloads/musicdl-web-2.4-python.tar" \
        --output "../musicdl-web-2.5.tar" \
        --tag "musicdl-web:2.5" \
        --source "backend" \
        --target-dir "app/backend" \
        --set-env "MUSICDL_SEARCH_TIMEOUT=180"

校验：
    python scripts/verify-image.py "../musicdl-web-2.5.tar"
"""
import argparse
import datetime
import gzip
import hashlib
import io
import json
import os
import sys
import tarfile

EXCLUDE_DIRS = {"__pycache__", ".cache", "downloads", "static.orig", ".git", ".venv", "venv"}
EXCLUDE_EXTS = (".pyc", ".pyo", ".log", ".tar")


def collect_entries(source, target_dir):
    """收集目录项与文件项，生成与 BuildKit COPY 一致的层级结构（含父目录条目）。"""
    target_clean = target_dir.strip("/")
    parts = [p for p in target_clean.split("/") if p]
    dir_entries = []
    acc = []
    for p in parts:
        acc.append(p)
        dir_entries.append("/".join(acc))

    file_entries = []
    for root, dirs, names in os.walk(source):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS)
        rel_root = os.path.relpath(root, source).replace(os.sep, "/")
        if rel_root != ".":
            dir_entries.append(f"{target_clean}/{rel_root}")
        for name in sorted(names):
            if name.endswith(EXCLUDE_EXTS):
                continue
            local = os.path.join(root, name)
            rel = os.path.relpath(local, source).replace(os.sep, "/")
            file_entries.append((f"{target_clean}/{rel}", local))

    seen_dirs = set()
    ordered_dirs = []
    for d in dir_entries:
        if d not in seen_dirs:
            seen_dirs.add(d)
            ordered_dirs.append(d)
    return ordered_dirs, file_entries


def build_layer_tar(dir_entries, file_entries, mtime):
    """构造确定性未压缩层 tar（PAX_FORMAT, root:root, 目录 0755 / 文件 0644）。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as lt:
        for dname in dir_entries:
            ti = tarfile.TarInfo(dname)
            ti.type = tarfile.DIRTYPE
            ti.size = 0
            ti.mode = 0o755
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = mtime
            lt.addfile(ti)
        for arcname, local in file_entries:
            with open(local, "rb") as fh:
                data = fh.read()
            ti = tarfile.TarInfo(arcname)
            ti.size = len(data)
            ti.mode = 0o755 if arcname.endswith(".py") else 0o644
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = mtime
            lt.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def gzip_deterministic(raw_bytes, mtime=0):
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=mtime) as gz:
        gz.write(raw_bytes)
    return buf.getvalue()


def apply_env_overrides(cfg, env_pairs):
    if not env_pairs:
        return
    env_list = list(cfg.setdefault("config", {}).get("Env") or [])
    env_index = {}
    for idx, item in enumerate(env_list):
        if "=" in item:
            env_index[item.split("=", 1)[0]] = idx
    for pair in env_pairs:
        if "=" not in pair:
            raise SystemExit(f"--set-env 格式错误（应为 KEY=VALUE）：{pair!r}")
        k, _ = pair.split("=", 1)
        if k in env_index:
            env_list[env_index[k]] = pair
        else:
            env_index[k] = len(env_list)
            env_list.append(pair)
    cfg["config"]["Env"] = env_list


def detect_replaceable_layer(tf, layers, target_clean):
    """检测基础镜像中专用于 COPY <app> /<target_dir> 的那一层的下标。"""
    prefix = target_clean.rstrip("/") + "/"
    top_root = target_clean.split("/", 1)[0]
    candidates = []
    for idx, lpath in enumerate(layers):
        fh = tf.extractfile(lpath)
        if not fh:
            continue
        try:
            with tarfile.open(fileobj=fh, mode="r:*") as ltf:
                names = [m.name.lstrip("./").rstrip("/") for m in ltf.getmembers() if m.name.lstrip("./").rstrip("/")]
        except tarfile.TarError:
            continue
        if not names:
            continue
        has_target_files = any(n.startswith(prefix) for n in names)
        only_target_tree = all(
            n == top_root or n == target_clean or n.startswith(prefix)
            for n in names
        )
        if has_target_files and only_target_tree:
            candidates.append(idx)
    return candidates[-1] if candidates else None


def build_oci_hybrid(src_tf, args, dir_entries, file_entries, now, now_iso):
    manifest = json.loads(src_tf.extractfile("manifest.json").read().decode("utf-8"))[0]
    cfg = json.loads(src_tf.extractfile(manifest["Config"]).read().decode("utf-8"))

    if cfg.get("architecture") != "amd64" or cfg.get("os") != "linux":
        raise SystemExit(
            f"基础镜像架构不是 linux/amd64：{cfg.get('os')}/{cfg.get('architecture')}"
        )

    apply_env_overrides(cfg, args.set_env)

    mtime = int(now.timestamp())
    layer_tar_bytes = build_layer_tar(dir_entries, file_entries, mtime)
    diff_id = "sha256:" + hashlib.sha256(layer_tar_bytes).hexdigest()
    layer_gz_bytes = gzip_deterministic(layer_tar_bytes, mtime=mtime)
    layer_blob_hex = hashlib.sha256(layer_gz_bytes).hexdigest()
    layer_blob_path = f"blobs/sha256/{layer_blob_hex}"

    old_layers = list(manifest["Layers"])
    target_clean = args.target_dir.strip("/")
    replace_idx = None if args.append_only else detect_replaceable_layer(src_tf, old_layers, target_clean)

    cfg["created"] = now_iso
    if replace_idx is not None:
        new_layers = list(old_layers)
        new_layers[replace_idx] = layer_blob_path
        cfg["rootfs"]["diff_ids"][replace_idx] = diff_id
        # 同步更新对应非 empty_layer 的 history 时间戳
        non_empty_idx = -1
        for h in cfg.get("history", []):
            if not h.get("empty_layer"):
                non_empty_idx += 1
                if non_empty_idx == replace_idx:
                    h["created"] = now_iso
                    h["created_by"] = f"COPY {args.source.rstrip('/')} /{target_clean} # buildkit"
                    break
        mode_desc = f"替换第 {replace_idx} 层（总 {len(new_layers)} 层）"
    else:
        new_layers = old_layers + [layer_blob_path]
        cfg["rootfs"]["diff_ids"].append(diff_id)
        cfg.setdefault("history", []).append({
            "created": now_iso,
            "created_by": f"COPY {args.source.rstrip('/')} /{target_clean} # buildkit",
            "comment": "buildkit.dockerfile.v0",
        })
        mode_desc = f"追加新层（原 {len(old_layers)} + 1 = {len(new_layers)} 层）"

    cfg_bytes = json.dumps(cfg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    cfg_hex = hashlib.sha256(cfg_bytes).hexdigest()
    cfg_blob_path = f"blobs/sha256/{cfg_hex}"

    # 收集所有保留层的压缩字节大小以构造 OCI Image Manifest
    layer_descriptors = []
    retained_blobs = {}
    for lpath in new_layers:
        if lpath == layer_blob_path:
            size = len(layer_gz_bytes)
            digest = f"sha256:{layer_blob_hex}"
        else:
            member = src_tf.getmember(lpath)
            size = member.size
            digest = "sha256:" + lpath.rsplit("/", 1)[-1]
            retained_blobs[lpath] = member
        layer_descriptors.append({
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": digest,
            "size": size,
        })

    oci_manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": f"sha256:{cfg_hex}",
            "size": len(cfg_bytes),
        },
        "layers": layer_descriptors,
    }
    oci_manifest_bytes = json.dumps(oci_manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    oci_manifest_hex = hashlib.sha256(oci_manifest_bytes).hexdigest()

    oci_sub_index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": f"sha256:{oci_manifest_hex}",
                "size": len(oci_manifest_bytes),
                "platform": {
                    "architecture": cfg.get("architecture", "amd64"),
                    "os": cfg.get("os", "linux"),
                },
            }
        ],
    }
    oci_sub_index_bytes = json.dumps(oci_sub_index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    oci_sub_index_hex = hashlib.sha256(oci_sub_index_bytes).hexdigest()

    repo, _, tag = args.tag.partition(":")
    tag = tag or "latest"
    full_ref = f"docker.io/library/{repo}:{tag}" if "/" not in repo else f"{repo}:{tag}"
    root_index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": f"sha256:{oci_sub_index_hex}",
                "size": len(oci_sub_index_bytes),
                "annotations": {
                    "io.containerd.image.name": full_ref,
                    "org.opencontainers.image.ref.name": tag,
                },
            }
        ],
    }
    root_index_bytes = json.dumps(root_index, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    docker_manifest = [{
        "Config": cfg_blob_path,
        "RepoTags": [f"{repo}:{tag}"],
        "Layers": new_layers,
    }]
    docker_manifest_bytes = json.dumps(docker_manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    oci_layout_bytes = b'{"imageLayoutVersion":"1.0.0"}'

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with tarfile.open(args.output, "w", format=tarfile.PAX_FORMAT) as out:
        def add_dir(name):
            ti = tarfile.TarInfo(name)
            ti.type = tarfile.DIRTYPE
            ti.size = 0
            ti.mode = 0o755
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = mtime
            out.addfile(ti)

        def add_bytes(name, data):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = 0o644
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = mtime
            out.addfile(ti, io.BytesIO(data))

        add_dir("blobs")
        add_dir("blobs/sha256")

        for bpath in sorted(retained_blobs):
            m = retained_blobs[bpath]
            ti = tarfile.TarInfo(bpath)
            ti.size = m.size
            ti.mode = 0o644
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = m.mtime or mtime
            out.addfile(ti, src_tf.extractfile(m))

        new_blobs = {
            layer_blob_path: layer_gz_bytes,
            cfg_blob_path: cfg_bytes,
            f"blobs/sha256/{oci_manifest_hex}": oci_manifest_bytes,
            f"blobs/sha256/{oci_sub_index_hex}": oci_sub_index_bytes,
        }
        for bpath in sorted(new_blobs):
            if bpath not in retained_blobs:
                add_bytes(bpath, new_blobs[bpath])

        add_bytes("index.json", root_index_bytes)
        add_bytes("manifest.json", docker_manifest_bytes)
        add_bytes("oci-layout", oci_layout_bytes)

    print("格式  : OCI + Docker Hybrid (linux/amd64)")
    print("模式  :", mode_desc)
    print("输出  :", args.output)
    print("大小  : %.1f MB" % (os.path.getsize(args.output) / 1024 / 1024))
    print("tag   :", f"{repo}:{tag}")
    print("文件数: %d 个（目录 %d 个）" % (len(file_entries), len(dir_entries)))
    print("layer :", layer_blob_path)
    print("diffid:", diff_id)


def build_legacy_v1(src_tf, args, dir_entries, file_entries, now, now_iso):
    manifest = json.loads(src_tf.extractfile("manifest.json").read().decode("utf-8"))[0]
    cfg = json.loads(src_tf.extractfile(manifest["Config"]).read().decode("utf-8"))
    apply_env_overrides(cfg, args.set_env)

    mtime = int(now.timestamp())
    layer_bytes = build_layer_tar(dir_entries, file_entries, mtime)
    diffid = "sha256:" + hashlib.sha256(layer_bytes).hexdigest()
    layer_id = hashlib.sha256(diffid.encode()).hexdigest()

    cfg["created"] = now_iso
    cfg["rootfs"]["diff_ids"].append(diffid)
    cfg.setdefault("history", []).append({
        "created": now_iso,
        "created_by": "COPY %s /%s # buildkit" % (args.source.rstrip("/"), args.target_dir.strip("/")),
        "comment": "buildkit.dockerfile.v0",
    })
    cfg_bytes = json.dumps(cfg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    cfg_name = hashlib.sha256(cfg_bytes).hexdigest() + ".json"

    layers = list(manifest["Layers"]) + [layer_id + "/layer.tar"]
    repo, _, tag = args.tag.partition(":")
    new_manifest = [{"Config": cfg_name, "RepoTags": [args.tag], "Layers": layers}]
    repositories = {repo: {tag or "latest": layer_id}}

    skip = {"manifest.json", "repositories", manifest["Config"]}
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with tarfile.open(args.output, "w", format=tarfile.PAX_FORMAT) as out:
        def add(name, data):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = 0o644
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mtime = mtime
            out.addfile(ti, io.BytesIO(data))

        add(cfg_name, cfg_bytes)
        for m in src_tf:
            if m.name in skip:
                continue
            out.addfile(m, src_tf.extractfile(m))

        add(layer_id + "/VERSION", b"1.0")
        tmpl = json.loads(src_tf.extractfile(manifest["Layers"][-1].split("/")[0] + "/json").read().decode("utf-8"))
        tmpl.update({"id": layer_id, "parent": manifest["Layers"][-1].split("/")[0], "created": now_iso})
        tmpl.setdefault("container_config", {})["Cmd"] = [
            "/bin/sh", "-c", "#(nop) COPY %s /%s" % (args.source, args.target_dir)]
        add(layer_id + "/json", json.dumps(tmpl, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        add(layer_id + "/layer.tar", layer_bytes)

        add("manifest.json", json.dumps(new_manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        add("repositories", json.dumps(repositories, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    print("格式  : Legacy Docker v1.2")
    print("输出  :", args.output)
    print("大小  : %.1f MB" % (os.path.getsize(args.output) / 1024 / 1024))
    print("tag   :", args.tag)
    print("层数  : %d（原 %d + 增量 1）" % (len(layers), len(manifest["Layers"])))
    print("diffid:", diffid)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="原始镜像 tar（docker save 产物）")
    ap.add_argument("--output", required=True, help="输出镜像 tar")
    ap.add_argument("--tag", required=True, help="新 tag，如 musicdl-web:2.5")
    ap.add_argument("--source", required=True, help="本地要打进镜像的目录")
    ap.add_argument("--target-dir", default="app/backend", help="在容器里的目标目录")
    ap.add_argument("--set-env", action="append", default=[], help="覆盖镜像环境变量 KEY=VALUE（可多次指定）")
    ap.add_argument("--append-only", action="store_true", help="强制追加新层而不替换已有应用层")
    args = ap.parse_args()

    dir_entries, file_entries = collect_entries(args.source, args.target_dir)
    if not file_entries:
        sys.exit("没有可打包的文件：" + args.source)

    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    with tarfile.open(args.base, "r") as src_tf:
        names = set(src_tf.getnames())
        if "oci-layout" in names and "index.json" in names:
            build_oci_hybrid(src_tf, args, dir_entries, file_entries, now, now_iso)
        else:
            build_legacy_v1(src_tf, args, dir_entries, file_entries, now, now_iso)


if __name__ == "__main__":
    main()
