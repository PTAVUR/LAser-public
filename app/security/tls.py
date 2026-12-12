"""自动生成本机 HTTPS 证书。

远程访问的 LAN 直连需要 HTTPS，但普通用户不应该去碰
`REMOTE_TLS_CERT/KEY`。这里生成一套**只属于这台机器**的本地 CA + leaf：

- CA 10 年，leaf 1 年；leaf 到期或 SAN 变化时自动续签；
- CA 私钥和 leaf 私钥只落在一个不在工作区读区/写区里的私有目录；
- 手机 App 用 CA 公钥固定（配对时拿到 CA 证书和指纹）；
- 浏览器需要用户首次安装 CA，这是浏览器的信任模型决定的。

为什么会单独一个模块：证书生成、SAN 判断、续签都要能脱离 FastAPI
单独测试；`desktop.py` 只负责拿路径去起 uvicorn。
"""
from __future__ import annotations

import contextlib
import ipaddress
import os
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

CA_CERT_FILE = "ca.crt"
CA_KEY_FILE = "ca.key"
LEAF_CERT_FILE = "server.crt"
LEAF_KEY_FILE = "server.key"
CA_DAYS = 3650
LEAF_DAYS = 365
RENEW_BEFORE_DAYS = 30


def default_home() -> Path:
    """证书私钥的默认目录：放在用户应用数据里，不放工作区。

    工作区是模型可读的（用户可以把读区设成 workspace 根），私钥绝不能
    跟着工作区走。Windows 用 LOCALAPPDATA，其它平台用 XDG/主目录。
    """
    if os.name == "nt":
        base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "LAser" / "tls"
    base = os.getenv("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "laser" / "tls"


@dataclass(frozen=True)
class TlsMaterial:
    """一套可交给 uvicorn 的证书路径，附带配对要用的指纹。"""

    cert_path: Path
    key_path: Path
    ca_path: Path
    ca_fingerprint: str
    leaf_fingerprint: str
    names: tuple[str, ...]


def local_ipv4_addresses() -> tuple[str, ...]:
    """本机可能被手机访问到的 IPv4 地址。

    只从主机名解析结果里取，不发起外网连接；包含回环/私网/链路本地。
    顺序稳定，方便证书 SAN 比较时不受集合顺序影响。
    """
    found: set[str] = set()
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    for info in infos:
        try:
            ip = str(info[4][0]).split("%")[0]
            addr = ipaddress.ip_address(ip)
        except (IndexError, ValueError):
            continue
        if addr.is_unspecified or addr.is_multicast:
            continue
        if addr in ipaddress.ip_network("198.18.0.0/15"):
            continue
        if addr.is_loopback or addr.is_private or addr.is_link_local:
            found.add(str(addr))
    # 有些 Windows 机器 getaddrinfo(主机名) 只返回一个地址；再问一次
    # gethostbyname_ex 通常能拿到全部网卡地址（仍然只在本地解析）。
    try:
        _, _, ips = socket.gethostbyname_ex(socket.gethostname())
        for ip in ips:
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if addr.is_unspecified or addr.is_multicast:
                continue
            if addr in ipaddress.ip_network("198.18.0.0/15"):
                continue
            if addr.is_loopback or addr.is_private or addr.is_link_local:
                found.add(str(addr))
    except OSError:
        pass
    return tuple(sorted(found))


def desired_names(extra_hosts: Iterable[str] = ()) -> tuple[str, ...]:
    """证书应该覆盖的主机名/IP。"""
    names: set[str] = {"127.0.0.1", "::1", "localhost"}
    try:
        host = socket.gethostname().strip().rstrip(".").lower()
    except OSError:
        host = ""
    if host:
        names.add(host)
    for ip in local_ipv4_addresses():
        names.add(ip)
    for raw in extra_hosts:
        text = str(raw or "").strip().rstrip(".").lower()
        if text:
            names.add(text)
    return tuple(sorted(names))


def _fingerprint(cert) -> str:
    from cryptography.hazmat.primitives import hashes, serialization

    digest = hashes.Hash(hashes.SHA256())
    digest.update(cert.public_bytes(serialization.Encoding.DER))
    return digest.finalize().hex()


def fingerprint_file(path: Path) -> str:
    """证书文件（PEM）的 SHA-256 指纹；读不了返回空串。"""
    try:
        return _fingerprint(_load_cert(Path(path)))
    except Exception:  # noqa: BLE001
        return ""


def _cert_names(cert) -> set[str]:
    from cryptography import x509

    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    names: set[str] = set()
    for value in san.get_values_for_type(x509.DNSName):
        names.add(str(value).lower())
    for value in san.get_values_for_type(x509.IPAddress):
        names.add(str(value))
    return names


def _load_cert(path: Path):
    from cryptography import x509

    return x509.load_pem_x509_certificate(path.read_bytes())


def _load_key(path: Path):
    from cryptography.hazmat.primitives import serialization

    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def _tighten_private_acl(path: Path) -> None:
    """Windows 上尽量把私钥 ACL 收紧到当前用户 + SYSTEM。

    POSIX 的 chmod 600 在 NTFS 上不等价；如果不处理，同机其他用户可能读到
    CA/leaf 私钥。icacls 失败时保持原状（不能因为权限加固失败就让 TLS 起不来）。
    """
    if os.name != "nt":
        return
    user = (os.getenv("USERNAME") or "").strip()
    if not user:
        return
    try:
        import subprocess

        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            check=False, capture_output=True, timeout=10,
        )
    except Exception:  # noqa: BLE001 —— 加固是加分项，失败不影响 TLS 本身
        pass


def _write_private(path: Path, data: bytes) -> None:
    """先写临时文件再替换；Windows 上 os.replace 是原子的。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if path.suffix.lower() == ".key":
        _tighten_private_acl(path)


def _valid_ca(cert, key, now: datetime) -> bool:
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        if not cert.not_valid_after_utc > now + timedelta(days=RENEW_BEFORE_DAYS):
            return False
        if cert.not_valid_before_utc > now:
            return False
        try:
            if key.public_key().public_numbers() != cert.public_key().public_numbers():
                return False
        except AttributeError:
            return False
        # 只接受自己签自己的 CA，避免误用别的证书。
        cert.public_key().verify(
            cert.signature,
            cert.tbs_certificate_bytes,
            ec.ECDSA(cert.signature_hash_algorithm),
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def _valid_leaf(cert, ca_cert, now: datetime, want_names: set[str]) -> bool:
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        if cert.not_valid_after_utc <= now + timedelta(days=RENEW_BEFORE_DAYS):
            return False
        if cert.not_valid_before_utc > now:
            return False
        if not want_names.issubset(_cert_names(cert)):
            return False
        ca_cert.public_key().verify(
            cert.signature,
            cert.tbs_certificate_bytes,
            ec.ECDSA(cert.signature_hash_algorithm),
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def _make_ca(now: datetime):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "LAser Local CA"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "LAser"),
    ])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    return key, cert, key_pem, cert_pem


def _make_leaf(ca_key, ca_cert, names: tuple[str, ...], now: datetime):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    dns: list[str] = []
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for name in names:
        try:
            ips.append(ipaddress.ip_address(name))
        except ValueError:
            dns.append(name)
    sans: list[x509.GeneralName] = [x509.DNSName(n) for n in dns]
    sans.extend(x509.IPAddress(ip) for ip in ips)
    common = dns[0] if dns else (str(ips[0]) if ips else "laser.local")
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, common),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "LAser"),
    ])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=LEAF_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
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
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    return key_pem, cert_pem


_TLS_LOCK = threading.Lock()


@contextlib.contextmanager
def _process_lock(home: Path):
    """跨进程串行生成证书。

    只靠进程内锁不够：`--selftest` / `--headless` 不经过桌面单实例 mutex，
    两个进程同时写 CA/leaf 会交错出“A 的 key + B 的 cert”。这里用系统
    文件锁把生成段串起来（Windows msvcrt / POSIX flock）。
    """
    home.mkdir(parents=True, exist_ok=True)
    lock_path = home / ".tls.lock"
    fh = open(lock_path, "a+b")
    try:
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"0")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 30.0
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("等待 TLS 证书锁超时")
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def ensure_tls_material(home: Path, extra_hosts: Iterable[str] = ()) -> TlsMaterial:
    """同一进程内串行生成；跨进程用 `.tls.lock` 文件锁。"""
    with _TLS_LOCK:
        with _process_lock(Path(home)):
            return _ensure_tls_material(home, extra_hosts)


def validate_material(cert_path: Path, key_path: Path,
                      names: Iterable[str] | None = None) -> tuple[bool, str]:
    """校验一对证书/私钥能否真正用于 TLS（而不是只看文件存在）。"""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        cert = x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
        key = serialization.load_pem_private_key(Path(key_path).read_bytes(),
                                                 password=None)
        now = datetime.now(timezone.utc)
        if cert.not_valid_after_utc <= now:
            return False, "证书已过期"
        if cert.not_valid_before_utc > now:
            return False, "证书尚未生效"
        if key.public_key().public_numbers() != cert.public_key().public_numbers():
            return False, "证书与私钥不配对"
        if names:
            want = {str(x).strip().rstrip(".").lower() for x in names if str(x).strip()}
            have = _cert_names(cert)
            if not want.issubset(have):
                return False, "证书 SAN 不覆盖当前地址：" + ",".join(sorted(want - have))
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def _ensure_tls_material(home: Path, extra_hosts: Iterable[str] = ()) -> TlsMaterial:
    """保证 `home` 里有一套当前可用的 CA + leaf。"""
    try:
        from cryptography import x509  # noqa: F401
    except ImportError as e:  # pragma: no cover - 打包/依赖缺失路径
        raise RuntimeError(
            "缺少 cryptography，无法自动生成本机 HTTPS 证书；"
            "请重新安装依赖（pip install cryptography）"
        ) from e

    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    ca_cert_path = home / CA_CERT_FILE
    ca_key_path = home / CA_KEY_FILE
    leaf_cert_path = home / LEAF_CERT_FILE
    leaf_key_path = home / LEAF_KEY_FILE

    ca_key = ca_cert = None
    if ca_cert_path.is_file() and ca_key_path.is_file():
        try:
            ca_key = _load_key(ca_key_path)
            ca_cert = _load_cert(ca_cert_path)
            if not _valid_ca(ca_cert, ca_key, now):
                ca_key = ca_cert = None
        except Exception:  # noqa: BLE001
            ca_key = ca_cert = None
    if ca_cert is None or ca_key is None:
        ca_key, ca_cert, ca_key_pem, ca_cert_pem = _make_ca(now)
        _write_private(ca_key_path, ca_key_pem)
        _write_private(ca_cert_path, ca_cert_pem)

    names = desired_names(extra_hosts)
    want = set(names)
    leaf_ok = False
    if leaf_cert_path.is_file() and leaf_key_path.is_file():
        try:
            leaf_cert = _load_cert(leaf_cert_path)
            leaf_key = _load_key(leaf_key_path)
            # 私钥和证书必须是一对；只检查 SAN/签名不够，错配会让 uvicorn
            # 启动时才报 SSL 错误。
            leaf_ok = (leaf_key.public_key().public_numbers()
                       == leaf_cert.public_key().public_numbers()
                       and _valid_leaf(leaf_cert, ca_cert, now, want))
        except Exception:  # noqa: BLE001
            leaf_ok = False
    if not leaf_ok:
        leaf_key_pem, leaf_cert_pem = _make_leaf(ca_key, ca_cert, names, now)
        _write_private(leaf_key_path, leaf_key_pem)
        _write_private(leaf_cert_path,
                       leaf_cert_pem.rstrip() + b"\n" + ca_cert_path.read_bytes())
    else:
        # uvicorn 只发证书文件里的链。把 CA 也放进 leaf 文件，手机 App 才能
        # 用配对时拿到的 CA 指纹校验“当前 leaf 确实由这把 CA 签发”。
        leaf_bytes = leaf_cert_path.read_bytes()
        ca_bytes = ca_cert_path.read_bytes()
        if ca_bytes not in leaf_bytes:
            _write_private(leaf_cert_path, leaf_bytes.rstrip() + b"\n" + ca_bytes)

    leaf_cert = _load_cert(leaf_cert_path)
    return TlsMaterial(
        cert_path=leaf_cert_path,
        key_path=leaf_key_path,
        ca_path=ca_cert_path,
        ca_fingerprint=_fingerprint(ca_cert),
        leaf_fingerprint=_fingerprint(leaf_cert),
        names=names,
    )
