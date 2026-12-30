#!/usr/bin/env python3
"""校验 docker save 镜像归档完整性（同时支持 Docker 25+/OCI 混合归档与传统 v1.2 归档）。

检查项：
1. manifest.json、RepoTags、Config 存在且 JSON 可解析；
2. 架构与系统：os == linux 且 architecture == amd64 (x86_64)；
3. OCI 混合归档：oci-layout、index.json -> OCI Image Index -> OCI Image Manifest 全链路
   blob sha256 与字节长度 100% 匹配；
4. 所有层的压缩 blob sha256（若有）与解压后 tar 流的 sha256（diff_id）与 config.rootfs.diff_ids 一一对应；
5. 容器入口 Cmd 指向的文件在镜像层中真实存在。

用法：
    python scripts/verify-image.py ../musicdl-web-2.5.tar
"""
import gzip
import hashlib
import json
import sys
import tarfile


def sha256_and_size(tf, name):
    h = hashlib.sha256()
    total = 0
    fh = tf.extractfile(name)
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        h.update(chunk)
        total += len(chunk)
    return h.hexdigest(), total


def uncompressed_tar_sha256(tf, name):
    """返回层解压后原始 tar 字节流的 sha256（兼容 gzip 压缩层与未压缩层）。"""
    fh = tf.extractfile(name)
    head = fh.read(2)
    fh = tf.extractfile(name)
    h = hashlib.sha256()
    if head == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=fh, mode="rb") as gz:
            for chunk in iter(lambda: gz.read(1 << 20), b""):
                h.update(chunk)
    else:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    if len(sys.argv) < 2:
        sys.exit("用法: python verify-image.py <image.tar>")
    path = sys.argv[1]
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("  OK   " if cond else "  FAIL ") + msg)
        ok = ok and bool(cond)

    with tarfile.open(path, "r") as tf:
        names = set(tf.getnames())
        is_oci = "oci-layout" in names and "index.json" in names
        print("归档格式:", "OCI + Docker Hybrid" if is_oci else "Legacy Docker v1.2")

        check("manifest.json" in names, "manifest.json 存在")
        if not is_oci:
            check("repositories" in names, "repositories 存在")

        man = json.loads(tf.extractfile("manifest.json").read().decode("utf-8"))[0]
        check(bool(man.get("RepoTags")), "RepoTags = %s" % man.get("RepoTags"))
        cfg_name = man["Config"]
        check(cfg_name in names, "config 存在: " + cfg_name)
        cfg = json.loads(tf.extractfile(cfg_name).read().decode("utf-8"))

        if cfg_name.startswith("blobs/sha256/"):
            expect_cfg_hex = cfg_name.rsplit("/", 1)[-1]
            actual_cfg_hex, actual_cfg_size = sha256_and_size(tf, cfg_name)
            check(actual_cfg_hex == expect_cfg_hex, f"config blob sha256 匹配 ({actual_cfg_size} B)")

        if is_oci:
            layout = json.loads(tf.extractfile("oci-layout").read().decode("utf-8"))
            check(layout.get("imageLayoutVersion") == "1.0.0", "oci-layout 版本 = 1.0.0")
            root_idx = json.loads(tf.extractfile("index.json").read().decode("utf-8"))
            check(bool(root_idx.get("manifests")), "index.json 含 manifests")
            desc0 = root_idx["manifests"][0]
            d0_hex = desc0["digest"].split(":", 1)[1]
            d0_path = f"blobs/sha256/{d0_hex}"
            check(d0_path in names, f"index 指向的 blob 存在: {d0_path}")
            got_hex, got_sz = sha256_and_size(tf, d0_path)
            check(got_hex == d0_hex and got_sz == desc0["size"], "顶层描述符 sha256/size 匹配")

            obj0 = json.loads(tf.extractfile(d0_path).read().decode("utf-8"))
            if obj0.get("mediaType") == "application/vnd.oci.image.index.v1+json":
                img_descs = [
                    m for m in obj0.get("manifests", [])
                    if m.get("annotations", {}).get("vnd.docker.reference.type") != "attestation-manifest"
                ]
                check(bool(img_descs), "OCI Index 含主镜像 manifest")
                img_desc = img_descs[0]
                plat = img_desc.get("platform") or {}
                check(plat.get("os") == "linux" and plat.get("architecture") == "amd64",
                      f"OCI Index platform = {plat.get('os')}/{plat.get('architecture')}")
                m_hex = img_desc["digest"].split(":", 1)[1]
                m_path = f"blobs/sha256/{m_hex}"
                m_got_hex, m_got_sz = sha256_and_size(tf, m_path)
                check(m_got_hex == m_hex and m_got_sz == img_desc["size"], "OCI Manifest blob sha256/size 匹配")
                oci_man = json.loads(tf.extractfile(m_path).read().decode("utf-8"))
            else:
                oci_man = obj0

            check(oci_man["config"]["digest"] == "sha256:" + cfg_name.rsplit("/", 1)[-1],
                  "OCI Manifest 与 manifest.json 指向同一 Config")
            oci_layer_paths = ["blobs/sha256/" + l["digest"].split(":", 1)[1] for l in oci_man["layers"]]
            check(oci_layer_paths == man["Layers"], "OCI Manifest 与 manifest.json 层列表完全一致")

        layers = man["Layers"]
        diff_ids = cfg["rootfs"]["diff_ids"]
        check(len(layers) == len(diff_ids), "层数 = %d，diff_ids = %d" % (len(layers), len(diff_ids)))

        app_files = set()
        for i, (lpath, did) in enumerate(zip(layers, diff_ids)):
            if lpath.startswith("blobs/sha256/"):
                bhex, _ = sha256_and_size(tf, lpath)
                if bhex != lpath.rsplit("/", 1)[-1]:
                    check(False, f"第 {i} 层压缩 blob sha256 不匹配: {lpath}")
                    continue
            diff_hex = uncompressed_tar_sha256(tf, lpath)
            check(diff_hex == did.split(":", 1)[1], "第 %d 层 diff_id 匹配" % i)
            with tarfile.open(fileobj=tf.extractfile(lpath), mode="r:*") as ltf:
                for m in ltf.getmembers():
                    clean = m.name.lstrip("./")
                    if clean.startswith("app/") and m.isfile():
                        app_files.add("/" + clean)

        c = cfg.get("config", {})
        cmd = c.get("Cmd") or []
        check(bool(cmd), "Cmd = %s" % cmd)
        if len(cmd) >= 2 and cmd[-1].startswith("/app/"):
            check(cmd[-1] in app_files, f"入口文件存在于镜像层: {cmd[-1]}（共检测到 {len(app_files)} 个 /app 文件）")
        check(cfg.get("os") == "linux", "os = %s" % cfg.get("os"))
        check(cfg.get("architecture") == "amd64", "arch = %s (x86_64)" % cfg.get("architecture"))

    print("\n结果:", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
