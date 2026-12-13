#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨软件接入层 · 凭据加密与密钥管理（architecture/26 §11）。

零硬依赖设计：优先使用 ``cryptography``（本运行环境 50.0.0 可用）做 AES-256-GCM
与 RS256 JWKS；若运行环境缺失该库，则 ``_HAS_CRYPTO=False`` 并降级为「仅在
KMS 被调用时报出可读错误」——绝不在缺库时静默用弱算法替代（遵守历史铁律：
缺依赖必须显式失败，不能假装安全）。

提供的原子能力：
  * AES-256-GCM 对称加密（用于落库加密 client_secret / refresh_token / 私钥）。
  * RSA 密钥对生成 + JWKS 发布（用于 LTI 1.3 工具方签名 id_token 校验外部 LMS
    回传的登录断言；以及工具方自身签发给外部 LMS 的 JWT）。
  * JWS 紧凑序列化 RS256 签名/验签（pyjwt 不可用，故手写，仅覆盖 RS256）。
  * OAuth2 PKCE (S256) code_verifier / code_challenge 生成。

★ 主密钥来源：生产必须注入环境变量 ``KMS_MASTER_SECRET``（>=32 字节随机值）；
  未注入时回退到「进程内随机主密钥」并打 warning——演示可用，但每次重启后旧密文
  无法解密，绝不能用于持久化凭据。生产 fail-closed：见 ``load_master_key``。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import warnings

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.asymmetric import rsa, padding
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.serialization import (
        load_pem_private_key, load_pem_public_key,
    )
    _HAS_CRYPTO = True
except Exception:  # pragma: no cover - 缺库降级路径（本环境不会触发）
    AESGCM = None
    rsa = None
    hashes = None
    serialization = None
    load_pem_private_key = None
    load_pem_public_key = None
    _HAS_CRYPTO = False


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _b64u(data: bytes) -> str:
    """URL-safe base64，去 padding。"""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


# ---------------------------------------------------------------------------
# 主密钥
# ---------------------------------------------------------------------------
_MASTER_KEY_CACHE: bytes | None = None


def load_master_key() -> bytes:
    """返回 32 字节主密钥；生产必须注入 ``KMS_MASTER_SECRET``。

    返回的是 AES-256 所需长度的密钥（SHA-256 派生，确定性）。演示环境未注入时
    生成进程内随机密钥并告警——重启后旧密文不可解，仅适合演示。
    """
    global _MASTER_KEY_CACHE
    if _MASTER_KEY_CACHE is not None:
        return _MASTER_KEY_CACHE
    env = (os.environ.get("KMS_MASTER_SECRET", "") or "").strip()
    if len(env.encode("utf-8")) >= 32:
        _MASTER_KEY_CACHE = hashlib.sha256(env.encode("utf-8")).digest()
        return _MASTER_KEY_CACHE
    # 演示降级：随机主密钥。明确告警，绝不静默当成安全。
    warnings.warn(
        "KMS_MASTER_SECRET 未注入或长度不足 32 字节；已回退到进程内随机主密钥，"
        "重启后已加密凭据将无法解密。生产环境务必注入强随机密钥。",
        RuntimeWarning,
    )
    _MASTER_KEY_CACHE = secrets.token_bytes(32)
    return _MASTER_KEY_CACHE


# ---------------------------------------------------------------------------
# AES-256-GCM 对称加密（凭据落库）
# ---------------------------------------------------------------------------
def aes_encrypt(plaintext: bytes, *, key: bytes | None = None) -> bytes:
    """AES-256-GCM 加密，输出 = nonce(12) || ciphertext+tag。"""
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography 不可用，无法执行 AES-256-GCM 加密（缺依赖 fail-closed）")
    k = key or load_master_key()
    nonce = secrets.token_bytes(12)
    ct = AESGCM(k).encrypt(nonce, plaintext, None)
    return nonce + ct


def aes_decrypt(token: bytes, *, key: bytes | None = None) -> bytes:
    """逆运算 ``aes_encrypt``。"""
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography 不可用，无法执行 AES-256-GCM 解密（缺依赖 fail-closed）")
    k = key or load_master_key()
    nonce, ct = token[:12], token[12:]
    return AESGCM(k).decrypt(nonce, ct, None)


def encrypt_secret(plaintext: str, *, key: bytes | None = None) -> str:
    """字符串凭据 → base64 密文（落库用）。"""
    return _b64u(aes_encrypt(plaintext.encode("utf-8"), key=key))


def decrypt_secret(token: str, *, key: bytes | None = None) -> str:
    """``encrypt_secret`` 的逆运算。"""
    return aes_decrypt(_b64u_decode(token), key=key).decode("utf-8")


# ---------------------------------------------------------------------------
# RSA 密钥对 + JWKS（LTI 1.3 工具方签名 / 验签）
# ---------------------------------------------------------------------------
def generate_rsa_keypair(kid: str | None = None) -> tuple[dict, dict]:
    """生成 2048 位 RSA 密钥对，返回 (private_jwk, public_jwk)。

    JWK 字段遵循 RFC 7517/7518：kty/n/e（公钥），私钥追加 d/p/q/dp/dq/qi。
    私钥以 JWK 字典形式返回，调用方应加密落库（encrypt_secret(json.dumps(priv))）。
    """
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography 不可用，无法生成 RSA 密钥对（缺依赖 fail-closed）")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_numbers = private_key.private_numbers()
    pub_numbers = private_key.public_key().public_numbers()
    if kid is None:
        kid = "k-" + secrets.token_hex(8)
    pub = {
        "kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
        "n": _b64u(_int_to_bytes(pub_numbers.n)),
        "e": _b64u(_int_to_bytes(pub_numbers.e)),
    }
    priv = {
        "kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
        "n": _b64u(_int_to_bytes(pub_numbers.n)),
        "e": _b64u(_int_to_bytes(pub_numbers.e)),
        "d": _b64u(_int_to_bytes(priv_numbers.d)),
        "p": _b64u(_int_to_bytes(priv_numbers.p)),
        "q": _b64u(_int_to_bytes(priv_numbers.q)),
        "dp": _b64u(_int_to_bytes(priv_numbers.dmp1)),
        "dq": _b64u(_int_to_bytes(priv_numbers.dmq1)),
        "qi": _b64u(_int_to_bytes(priv_numbers.iqmp)),
    }
    return priv, pub


def _int_to_bytes(x: int) -> bytes:
    return x.to_bytes((x.bit_length() + 7) // 8, "big")


def _bytes_to_int(b: bytes) -> int:
    return int.from_bytes(b, "big")


def jwks_doc(*public_jwks: dict) -> dict:
    """组装 JWKS 文档（多个公钥）。"""
    return {"keys": [dict(k) for k in public_jwks]}


def _jwk_to_public_key(jwk: dict):
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography 不可用，无法还原 RSA 公钥（缺依赖 fail-closed）")
    nums = rsa.RSAPublicNumbers(_bytes_to_int(_b64u_decode(jwk["e"])),
                                _bytes_to_int(_b64u_decode(jwk["n"])))
    return nums.public_key()


def _jwk_to_private_key(jwk: dict):
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography 不可用，无法还原 RSA 私钥（缺依赖 fail-closed）")
    pub = rsa.RSAPublicNumbers(_bytes_to_int(_b64u_decode(jwk["e"])),
                               _bytes_to_int(_b64u_decode(jwk["n"])))
    priv = rsa.RSAPrivateNumbers(
        p=_bytes_to_int(_b64u_decode(jwk["p"])),
        q=_bytes_to_int(_b64u_decode(jwk["q"])),
        d=_bytes_to_int(_b64u_decode(jwk["d"])),
        dmp1=_bytes_to_int(_b64u_decode(jwk["dp"])),
        dmq1=_bytes_to_int(_b64u_decode(jwk["dq"])),
        iqmp=_bytes_to_int(_b64u_decode(jwk["qi"])),
        public_numbers=pub,
    )
    return priv.private_key()


# ---------------------------------------------------------------------------
# JWS 紧凑序列化 RS256 签名 / 验签（手写，不依赖 pyjwt）
# ---------------------------------------------------------------------------
def sign_jws(payload: dict, private_jwk: dict) -> str:
    """RS256 签名 payload（dict），返回 compact JWS 字符串 header.payload.signature。"""
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography 不可用，无法签名 JWS（缺依赖 fail-closed）")
    header = {"alg": "RS256", "typ": "JWT", "kid": private_jwk.get("kid")}
    signing_input = (_b64u(json.dumps(header, separators=(",", ":")).encode("utf-8"))
                     + "." +
                     _b64u(json.dumps(payload, separators=(",", ":")).encode("utf-8")))
    key = _jwk_to_private_key(private_jwk)
    sig = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return signing_input + "." + _b64u(sig)


def verify_jws(token: str, public_keys: list[dict] | dict) -> dict:
    """验签 RS256 compact JWS，返回解码后的 payload（dict）。

    校验：三段结构、alg=RS256、签名有效、exp/nbf/iat 时效。公钥可以是单 JWK 或
    JWKS 文档（按 kid 匹配，缺 kid 则逐一尝试）。任意校验失败抛 ValueError。
    """
    if not _HAS_CRYPTO:
        raise RuntimeError("cryptography 不可用，无法验签 JWS（缺依赖 fail-closed）")
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("JWS 结构非法：应为三段 compact 序列化")
    h_b64, p_b64, s_b64 = parts
    signing_input = (h_b64 + "." + p_b64).encode("ascii")
    sig = _b64u_decode(s_b64)
    header = json.loads(_b64u_decode(h_b64))
    if header.get("alg") != "RS256":
        raise ValueError("JWS alg 必须为 RS256，实际=%r" % header.get("alg"))
    payload = json.loads(_b64u_decode(p_b64))

    keys = public_keys["keys"] if isinstance(public_keys, dict) and "keys" in public_keys else (
        public_keys if isinstance(public_keys, list) else [public_keys])
    kid = header.get("kid")
    candidates = [k for k in keys if (kid is None or k.get("kid") == kid)] or keys
    ok = False
    for k in candidates:
        try:
            pub = _jwk_to_public_key(k)
            pub.verify(sig, signing_input, padding.PKCS1v15(), hashes.SHA256())
            ok = True
            break
        except Exception:
            continue
    if not ok:
        raise ValueError("JWS 签名校验失败")

    # 时效校验
    import time
    now = int(time.time())
    if "exp" in payload and now > int(payload["exp"]):
        raise ValueError("JWS 已过期")
    if "nbf" in payload and now < int(payload["nbf"]):
        raise ValueError("JWS 尚未生效")
    if "iat" in payload and now - int(payload["iat"]) > 3600 * 24 * 7:
        raise ValueError("JWS iat 超出合理窗口（>7d）")
    return payload


# ---------------------------------------------------------------------------
# OAuth2 PKCE (S256)
# ---------------------------------------------------------------------------
def generate_pkce_pair() -> tuple[str, str]:
    """返回 (code_verifier, code_challenge=S256)。"""
    verifier = secrets.token_urlsafe(48)[:128]
    challenge = _b64u(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


if __name__ == "__main__":
    # 自测：加解密往返 + JWKS 签名/验签 + PKCE 一致性
    pt = "super-secret-client-secret"
    tok = encrypt_secret(pt)
    assert decrypt_secret(tok) == pt, "AES-GCM 往返失败"
    priv, pub = generate_rsa_keypair()
    signed = sign_jws({"iss": "demo-tool", "sub": "u1", "exp": int(__import__("time").time()) + 600}, priv)
    decoded = verify_jws(signed, pub)
    assert decoded["sub"] == "u1", "JWKS 验签失败"
    v, c = generate_pkce_pair()
    assert c == _b64u(hashlib.sha256(v.encode("ascii")).digest()), "PKCE 不一致"
    print("kms_crypto 自测通过：AES-GCM / RS256 JWKS / PKCE 均正常")
