"""应用内自签 TLS：没有域名和 CA 也能让看板走 HTTPS。

看板一旦绑到非回环地址（服务器上必然是），Basic 口令就是明文过网。
这里不要求用户去申请证书：`tls = "auto"` 时自己签一张 ECDSA P-256 证书，
SAN 覆盖 localhost + 回环 + 主机名 + `[web] tls_hostnames`，私钥落 `certs/`（已 gitignore，0600）。
手机/电脑首次访问需要手动信任这张证书，属于自签的固有代价，README 里写了导入步骤。

三条启动规则（`uvicorn_kwargs`）：
- `auto`：非回环监听时启用 HTTPS，证书缺失或剩余有效期不足就补签；只监听 127.0.0.1 时保持 http，
  因为回环流量不出网卡，自签只会换来浏览器一次告警。已有的有效证书不覆盖。
- `off`：只在监听回环地址时允许，否则拒绝启动——宁可不起，也不要把口令裸奔出去。
- `manual`：证书由外部（真 CA / 反向代理）提供，只校验存在，绝不代签。
"""

from __future__ import annotations

import ipaddress
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from ..config import AppConfig, ConfigError

MAX_VALIDITY_DAYS = 825          # Apple / Chrome 不信任有效期超过 825 天的证书
RENEW_BEFORE_DAYS = 30           # 剩余不足一个月就自动补签，避免跑着跑着过期
KEY_MODE = 0o600
CERT_MODE = 0o644
DIR_MODE = 0o700


def cert_paths(cfg: AppConfig) -> tuple[Path, Path]:
    web = cfg.web
    cert = web.tls_certfile or (web.tls_dir / "cert.pem")
    key = web.tls_keyfile or (web.tls_dir / "key.pem")
    return Path(cert), Path(key)


def is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return host == "localhost"
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def host_names(cfg: AppConfig) -> list[str]:
    """签进 SAN 的名字：优先用户填的域名/IP（CN 也取这个），回环固定带上。"""
    names = list(cfg.web.tls_hostnames)
    host = cfg.web.host
    if host and host not in ("0.0.0.0", "::"):
        names.append(host)
    else:
        # 绑通配地址时用户多半会用这台机器的主 IP 访问，顺手签进去
        primary = _primary_ip()
        if primary:
            names.append(primary)
    names.extend(["localhost", "127.0.0.1", "::1"])
    try:
        names.append(socket.gethostname())
    except OSError:  # 容器里 gethostname 偶尔会失败，不影响其余 SAN
        pass
    out: list[str] = []
    for n in names:
        if n and n not in out:
            out.append(n)
    return out


def _primary_ip() -> str | None:
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except OSError:
        return None
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    return None if addr.is_loopback else ip


def _san(names: list[str]) -> x509.SubjectAlternativeName:
    items = []
    for n in names:
        try:
            items.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            items.append(x509.DNSName(n))
    return x509.SubjectAlternativeName(items)


def remaining_days(cert: x509.Certificate) -> float:
    return (cert.not_valid_after_utc - datetime.now(timezone.utc)).total_seconds() / 86400


def read_cert(path: Path) -> x509.Certificate | None:
    try:
        return x509.load_pem_x509_certificate(Path(path).read_bytes())
    except Exception:
        return None


def _usable(cert_path: Path) -> bool:
    cert = read_cert(cert_path)
    return cert is not None and remaining_days(cert) > RENEW_BEFORE_DAYS


def _write_key(key_path: Path, pem: bytes) -> None:
    # 先以 0600 打开再写，避免私钥短暂落在默认 umask 下
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, KEY_MODE)
    with os.fdopen(fd, "wb") as fh:
        fh.write(pem)
    os.chmod(key_path, KEY_MODE)


def ensure_signed(cfg: AppConfig, *, days: int = MAX_VALIDITY_DAYS, force: bool = False) -> tuple[Path, Path]:
    """签一张自签证书；已有可用证书且没接近到期时原样返回。"""
    cert_path, key_path = cert_paths(cfg)
    if not force and key_path.exists() and _usable(cert_path):
        return cert_path, key_path

    days = min(days, MAX_VALIDITY_DAYS)
    names = host_names(cfg)
    cert_dir = cert_path.parent
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_dir.chmod(DIR_MODE)

    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)                      # 自签：签发者就是自己
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))  # 容忍本机与对端时钟偏差
        .not_valid_after(now + timedelta(days=days))
        .add_extension(_san(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,   # ECDSA 签名不需要 RSA 密钥加密位
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
    )
    cert = builder.sign(key, hashes.SHA256())

    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    os.chmod(cert_path, CERT_MODE)
    _write_key(
        key_path,
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ),
    )
    return cert_path, key_path


def describe(cfg: AppConfig) -> str:
    cert_path, key_path = cert_paths(cfg)
    cert = read_cert(cert_path)
    if cert is None:
        return f"{cert_path}（尚未签发）  私钥 {key_path}"
    dns, ip = set(), set()
    try:
        ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        dns = set(ext.get_values_for_type(x509.DNSName))
        ip = {str(v) for v in ext.get_values_for_type(x509.IPAddress)}
    except x509.ExtensionNotFound:
        pass
    return (f"{cert_path}\n  私钥      {key_path}\n"
            f"  到期      {cert.not_valid_after_utc:%Y-%m-%d}（剩 {remaining_days(cert):.0f} 天）\n"
            f"  SHA256    {cert.fingerprint(hashes.SHA256()).hex()[:12]}\n"
            f"  SAN       {' '.join(sorted(dns))} {('| ' if dns else '')}"
            f"{' '.join(sorted(ip))}")


def uvicorn_kwargs(cfg: AppConfig) -> dict:
    """给出该传给 uvicorn.run 的 TLS 参数；不合法的组合直接拒绝启动。"""
    mode = cfg.web.tls
    if mode == "off":
        if not is_loopback(cfg.web.host):
            raise ConfigError(
                f"[web] host = \"{cfg.web.host}\" 不是回环地址，但 tls = \"off\"：\n"
                "  明文 HTTP 会把 Basic 口令和整页数据裸奔在网上。\n"
                "  要么把 [web] tls 设回 auto（自签证书，跑 `batrader web-cert` 看详情），\n"
                "  要么设 manual 并给出 tls_certfile / tls_keyfile，\n"
                "  要么只监听 127.0.0.1 再用反代终结 TLS。"
            )
        return {}

    cert_path, key_path = cert_paths(cfg)
    if mode == "manual":
        missing = [str(p) for p in (cert_path, key_path) if not Path(p).exists()]
        if missing:
            raise ConfigError(
                'tls = "manual" 要求证书已经存在，缺: ' + "、".join(missing)
                + "\n  改成 tls = \"auto\" 让看板自签，或把证书文件放到上述路径。"
            )
    elif mode == "auto" and is_loopback(cfg.web.host):
        # 只监听回环时流量根本不出网卡，自签换来的只是浏览器里一次告警
        return {}
    else:
        ensure_signed(cfg)

    key_path.chmod(KEY_MODE)
    return {"ssl_certfile": str(cert_path), "ssl_keyfile": str(key_path)}
