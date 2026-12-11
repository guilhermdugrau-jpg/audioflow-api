"""Autenticação do AudioFlow: e-mail + senha + código OTP.

Sem cookies e sem dependências externas:
* SQLite (stdlib) para usuários e códigos;
* PBKDF2-HMAC-SHA256 (stdlib) para senhas;
* HMAC-SHA256 (stdlib) para tokens ``Bearer``;
* Envio de e-mail por HTTPS (Apps Script/Brevo/Resend) ou SMTP.

IMPORTANTE (Railway): planos Free/Trial/Hobby BLOQUEIAM SMTP de saída.
Por isso o envio padrão é por HTTPS. Configure UMA das opções abaixo:

    AUDIOFLOW_EMAIL_WEBHOOK_URL     URL do Web App do Google Apps Script (Gmail)
    AUDIOFLOW_EMAIL_WEBHOOK_SECRET  segredo compartilhado com o Apps Script
    AUDIOFLOW_BREVO_API_KEY         API key do Brevo (300 e-mails/dia grátis)
    AUDIOFLOW_RESEND_API_KEY        API key do Resend

SMTP só funciona em planos Pro (ou localmente):
    AUDIOFLOW_SMTP_USER     Gmail que envia
    AUDIOFLOW_SMTP_PASS     senha de app do Gmail (16 caracteres)
    AUDIOFLOW_SMTP_FROM     remetente (padrão: SMTP_USER)

Outras variáveis:
    AUDIOFLOW_DB_PATH       caminho do SQLite (padrão: <data>/audioflow.db)
    AUDIOFLOW_SECRET        segredo para assinar tokens/OTP (obrigatório em prod)
    AUDIOFLOW_OTP_DEBUG     "1" mostra o código no log/resposta (só em dev)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

log = logging.getLogger("audioflow.auth")

# --- configuração ---------------------------------------------------------

_DATA_DIR = Path(os.environ.get("AUDIOFLOW_DATA_DIR", "/tmp/audioflow"))
DB_PATH = Path(os.environ.get("AUDIOFLOW_DB_PATH") or (_DATA_DIR / "audioflow.db"))

SECRET = os.environ.get("AUDIOFLOW_SECRET", "").strip()
if not SECRET:
    SECRET = secrets.token_hex(32)
    log.warning(
        "AUDIOFLOW_SECRET não definido; usando segredo temporário. "
        "Tokens serão invalidados a cada reinício."
    )

SMTP_HOST = os.environ.get("AUDIOFLOW_SMTP_HOST", "smtp.gmail.com").strip()
SMTP_PORT = int(os.environ.get("AUDIOFLOW_SMTP_PORT", "587"))
SMTP_USER = os.environ.get("AUDIOFLOW_SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("AUDIOFLOW_SMTP_PASS", "").strip()
SMTP_FROM = os.environ.get("AUDIOFLOW_SMTP_FROM", SMTP_USER).strip() or SMTP_USER

# Envio por HTTPS (funciona em qualquer plano do Railway).
EMAIL_WEBHOOK_URL = os.environ.get("AUDIOFLOW_EMAIL_WEBHOOK_URL", "").strip()
EMAIL_WEBHOOK_SECRET = os.environ.get("AUDIOFLOW_EMAIL_WEBHOOK_SECRET", "").strip()
BREVO_API_KEY = os.environ.get("AUDIOFLOW_BREVO_API_KEY", "").strip()
RESEND_API_KEY = os.environ.get("AUDIOFLOW_RESEND_API_KEY", "").strip()
# Railway Free/Hobby bloqueia SMTP. Defina AUDIOFLOW_SMTP_ENABLED=0 nesses planos.
SMTP_ENABLED = os.environ.get("AUDIOFLOW_SMTP_ENABLED", "1").strip() != "0"

OTP_DEBUG = os.environ.get("AUDIOFLOW_OTP_DEBUG", "0").strip() == "1"

# --- login admin fixo (sem e-mail/OTP) -------------------------------------
# Serve para acesso emergencial quando o envio de e-mail está indisponível.
# Troque a senha em produção: AUDIOFLOW_ADMIN_PASSWORD.
#
# CONFIGURAÇÃO (via variáveis de ambiente):
#   AUDIOFLOW_ADMIN_USER        Usuario admin (default: "vaca")
#   AUDIOFLOW_ADMIN_EMAIL       E-mail admin (default: "vaca@audioflow.local")
#   AUDIOFLOW_ADMIN_PASSWORD    Senha admin (default: "123" - ALTERE EM PROD!)
#   AUDIOFLOW_ADMIN_BYPASS_OTP  "1" = admin entra sem OTP (default), "0" = exige OTP
#
# O admin loga com: usuario="vaca" OU email="vaca@audioflow.local" + senha="123"
# Se AUDIOFLOW_ADMIN_BYPASS_OTP=0, o admin também recebe código por e-mail.
ADMIN_USER = os.environ.get("AUDIOFLOW_ADMIN_USER", "vaca").strip().lower()
ADMIN_EMAIL = os.environ.get("AUDIOFLOW_ADMIN_EMAIL", "vaca@audioflow.local").strip().lower()
ADMIN_PASSWORD = os.environ.get("AUDIOFLOW_ADMIN_PASSWORD", "123")
ADMIN_BYPASS_OTP = os.environ.get("AUDIOFLOW_ADMIN_BYPASS_OTP", "1").strip() == "1"

OTP_TTL_S = 10 * 60
OTP_MAX_ATTEMPTS = 5
OTP_COOLDOWN_S = 60
OTP_MAX_PER_HOUR = 5
TOKEN_TTL_S = 30 * 24 * 60 * 60
PBKDF2_ITERATIONS = 210_000

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class AuthError(RuntimeError):
    """Erro de autenticação com status HTTP sugerido."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class User:
    id: int
    email: str
    name: str
    verified: bool
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "verified": self.verified,
            "created_at": self.created_at,
        }


# --- banco ----------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                email         TEXT NOT NULL UNIQUE,
                name          TEXT NOT NULL DEFAULT '',
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                verified      INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT NOT NULL,
                last_login    TEXT
            );

            CREATE TABLE IF NOT EXISTS otp_codes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                email      TEXT NOT NULL,
                purpose    TEXT NOT NULL,
                code_hash  TEXT NOT NULL,
                attempts   INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_otp_email
                ON otp_codes(email, purpose, id DESC);
            """
        )
        _seed_admin(conn)
    log.info("banco de autenticação pronto em %s", DB_PATH)


def _seed_admin(conn: sqlite3.Connection) -> None:
    """Garante o usuario admin fixo (login sem OTP)."""
    if not ADMIN_PASSWORD:
        return
    salt, digest = _hash_password(ADMIN_PASSWORD)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    row = conn.execute(
        "SELECT id FROM users WHERE email = ?", (ADMIN_EMAIL,)
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE users SET name = ?, password_salt = ?, password_hash = ?, "
            "verified = 1 WHERE id = ?",
            ("Admin", salt, digest, row["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO users(email, name, password_salt, password_hash, "
            "verified, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (ADMIN_EMAIL, "Admin", salt, digest, now),
        )
    log.info("login admin pronto: usuario=%s", ADMIN_USER)


def _cleanup(conn: sqlite3.Connection) -> None:
    now = time.time()
    conn.execute("DELETE FROM otp_codes WHERE expires_at < ?", (now - 3600,))


# --- utilidades -----------------------------------------------------------

def normalize_email(email: str) -> str:
    clean = (email or "").strip().lower()
    if not _EMAIL_RE.match(clean) or len(clean) > 254:
        raise AuthError("Informe um e-mail válido.", 422)
    return clean


def validate_password(password: str) -> str:
    value = password or ""
    if len(value) < 8:
        raise AuthError("A senha precisa ter pelo menos 8 caracteres.", 422)
    if len(value) > 128:
        raise AuthError("A senha é longa demais.", 422)
    return value


def _hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return salt.hex(), digest.hex()


def _verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return hmac.compare_digest(digest.hex(), hash_hex)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_token(user_id: int) -> str:
    payload = json.dumps(
        {"uid": int(user_id), "exp": int(time.time()) + TOKEN_TTL_S},
        separators=(",", ":"),
    ).encode("utf-8")
    signature = hmac.new(SECRET.encode("utf-8"), payload, hashlib.sha256).digest()
    return _b64(payload) + "." + _b64(signature)


def parse_token(token: str) -> int | None:
    try:
        body, sig = (token or "").strip().split(".", 1)
        payload = _unb64(body)
        expected = hmac.new(
            SECRET.encode("utf-8"), payload, hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, _unb64(sig)):
            return None
        data = json.loads(payload.decode("utf-8"))
        if int(data.get("exp", 0)) < time.time():
            return None
        return int(data.get("uid") or 0) or None
    except Exception:
        return None


def _code_hash(email: str, purpose: str, code: str) -> str:
    raw = f"{email}|{purpose}|{code}".encode("utf-8")
    return hmac.new(SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def _send_email_smtp(to: str, subject: str, text_body: str, html_body: str | None) -> None:
    """Envio via SMTP (so funciona em planos Pro do Railway ou localmente)."""
    if not (SMTP_USER and SMTP_PASS):
        raise AuthError(
            "Envio de e-mail ainda não configurado. Defina AUDIOFLOW_BREVO_API_KEY, "
            "AUDIOFLOW_RESEND_API_KEY ou AUDIOFLOW_EMAIL_WEBHOOK_URL (HTTPS), "
            "ou AUDIOFLOW_SMTP_USER/AUDIOFLOW_SMTP_PASS (SMTP, apenas plano Pro).",
            503,
        )
    msg = EmailMessage()
    msg["From"] = SMTP_FROM or SMTP_USER
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=25) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise AuthError(
            "Falha de autenticacao no Gmail. Verifique AUDIOFLOW_SMTP_USER e "
            "AUDIOFLOW_SMTP_PASS (senha de app de 16 caracteres).",
            502,
        ) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise AuthError(
            f"Falha de conexao com o servidor SMTP ({SMTP_HOST}:{SMTP_PORT}): {exc}. "
            "Obs.: planos Free/Hobby do Railway bloqueiam SMTP; use uma API HTTPS.",
            502,
        ) from exc


def _send_email_brevo(to: str, subject: str, text_body: str, html_body: str | None) -> None:
    import json as _json
    import urllib.request

    if not SMTP_FROM:
        raise AuthError("Defina AUDIOFLOW_SMTP_FROM com o remetente verificado.", 503)
    payload = {
        "sender": {"email": _extract_email(SMTP_FROM), "name": _extract_name(SMTP_FROM)},
        "to": [{"email": to}],
        "subject": subject,
        "textContent": text_body,
    }
    if html_body:
        payload["htmlContent"] = html_body
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=_json.dumps(payload).encode("utf-8"),
        headers={
            "accept": "application/json",
            "api-key": BREVO_API_KEY,
            "content-type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            resp.read()
    except Exception as exc:
        detail = str(exc)
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]  # type: ignore[attr-defined]
        except Exception:
            pass
        raise AuthError(f"Falha no envio via Brevo: {detail}", 502) from exc


def _send_email_resend(to: str, subject: str, text_body: str, html_body: str | None) -> None:
    import json as _json
    import urllib.request

    if not SMTP_FROM:
        raise AuthError("Defina AUDIOFLOW_SMTP_FROM com o remetente verificado.", 503)
    payload = {
        "from": SMTP_FROM,
        "to": [to],
        "subject": subject,
        "text": text_body,
    }
    if html_body:
        payload["html"] = html_body
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=_json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + RESEND_API_KEY,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            resp.read()
    except Exception as exc:
        detail = str(exc)
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]  # type: ignore[attr-defined]
        except Exception:
            pass
        raise AuthError(f"Falha no envio via Resend: {detail}", 502) from exc


def _send_email_webhook(to: str, subject: str, text_body: str, html_body: str | None) -> None:
    """POST para um Web App do Google Apps Script que envia pelo Gmail."""
    import json as _json
    import urllib.request

    payload = {
        "secret": EMAIL_WEBHOOK_SECRET,
        "to": to,
        "subject": subject,
        "text": text_body,
        "html": html_body or "",
    }
    req = urllib.request.Request(
        EMAIL_WEBHOOK_URL,
        data=_json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = resp.read().decode("utf-8", "replace")
            if body and '"ok"' in body and "false" in body:
                raise AuthError(f"Webhook recusou o envio: {body[:200]}", 502)
    except AuthError:
        raise
    except Exception as exc:
        raise AuthError(f"Falha no webhook de e-mail: {exc}", 502) from exc


def _extract_email(value: str) -> str:
    m = re.search(r"<([^>]+)>", value)
    return m.group(1).strip() if m else value.strip()


def _extract_name(value: str) -> str:
    m = re.match(r"^\s*([^<]+?)\s*<", value)
    return m.group(1).strip() if m else "AudioFlow"


def _send_email(to: str, subject: str, text_body: str, html_body: str | None = None) -> None:
    """Envia e-mail usando o primeiro provedor HTTPS configurado.

    Ordem: Brevo -> Resend -> Webhook (Apps Script) -> SMTP.
    HTTPS funciona em qualquer plano do Railway; SMTP nao.
    """
    if BREVO_API_KEY:
        return _send_email_brevo(to, subject, text_body, html_body)
    if RESEND_API_KEY:
        return _send_email_resend(to, subject, text_body, html_body)
    if EMAIL_WEBHOOK_URL:
        return _send_email_webhook(to, subject, text_body, html_body)
    if not SMTP_ENABLED:
        raise AuthError(
            "Envio de e-mail não configurado. Defina AUDIOFLOW_BREVO_API_KEY, "
            "AUDIOFLOW_RESEND_API_KEY ou AUDIOFLOW_EMAIL_WEBHOOK_URL.",
            503,
        )
    return _send_email_smtp(to, subject, text_body, html_body)


def email_provider() -> str:
    if BREVO_API_KEY:
        return "brevo"
    if RESEND_API_KEY:
        return "resend"
    if EMAIL_WEBHOOK_URL:
        return "webhook"
    if SMTP_ENABLED and SMTP_USER and SMTP_PASS:
        return "smtp"
    return "none"


def email_configured() -> bool:
    return email_provider() != "none"


# --- templates de e-mail --------------------------------------------------

HTML_EMAIL_TEMPLATE = """
<!DOCTYPE html>
<html lang="pt-BR" xmlns="http://www.w3.org/1999/xhtml">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="X-UA-Compatible" content="IE=edge">
  <meta name="color-scheme" content="light">
  <meta name="supported-color-schemes" content="light">
  <title>{{titulo}}</title>
  <!--[if mso]>
  <style type="text/css">
    body, table, td { font-family: Arial, Helvetica, sans-serif !important; }
  </style>
  <![endif]-->
  <style type="text/css">
    :root { color-scheme: light; supported-color-schemes: light; }
    body { margin: 0 !important; padding: 0 !important; width: 100% !important; }
    table { border-collapse: collapse !important; }
    img { border: 0; line-height: 100%; outline: none; text-decoration: none; }
    @media screen and (max-width: 600px) {
      .wrap { padding: 18px 12px !important; }
      .card { width: 100% !important; }
      .px { padding-left: 22px !important; padding-right: 22px !important; }
      .code { font-size: 34px !important; line-height: 40px !important; letter-spacing: 7px !important; }
      .h1 { font-size: 21px !important; line-height: 28px !important; }
    }
  </style>
</head>
<body style="margin:0; padding:0; background-color:#EEF3EF; -webkit-text-size-adjust:100%; -ms-text-size-adjust:100%;">
  <div style="display:none; font-size:1px; color:#EEF3EF; line-height:1px; max-height:0; max-width:0; opacity:0; overflow:hidden; mso-hide:all;">
    Use o código para confirmar seu e-mail no AudioFlow.
  </div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#EEF3EF" style="background-color:#EEF3EF;">
    <tr>
      <td align="center" class="wrap" style="padding:32px 16px;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="card" style="width:100%; max-width:560px; background-color:#FFFFFF; border:1px solid #DCE8E1; border-radius:16px; overflow:hidden;">
          <tr>
            <td height="5" bgcolor="#22C55E" style="height:5px; line-height:5px; font-size:5px; background-color:#22C55E;">&nbsp;</td>
          </tr>
          <tr>
            <td bgcolor="#0B3D2A" class="px" style="padding:26px 34px 24px; background-color:#0B3D2A;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td align="left" style="font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:22px; line-height:26px; font-weight:700; color:#FFFFFF; letter-spacing:-0.3px;">
                    Audio<span style="color:#7CF5A8;">Flow</span>
                  </td>
                  <td align="right" style="font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:10px; line-height:14px; font-weight:700; color:#B8F5CC; letter-spacing:1.4px; text-transform:uppercase;">
                    Código de acesso
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="px" style="padding:34px 34px 8px; font-family:'Segoe UI', Arial, Helvetica, sans-serif;">
              <p class="h1" style="margin:0 0 10px; font-size:24px; line-height:32px; font-weight:700; color:#12261B; letter-spacing:-0.4px;">{{saudacao}}</p>
              <p style="margin:0 0 26px; font-size:15px; line-height:24px; color:#4A5D52;">{{mensagem}}</p>
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#F0FBF4; border:1px solid #B9E8CB; border-radius:12px;">
                <tr>
                  <td align="center" style="padding:22px 16px 24px;">
                    <p style="margin:0 0 8px; font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:11px; line-height:14px; font-weight:700; color:#3F7A58; letter-spacing:1.8px; text-transform:uppercase;">Seu código de verificação</p>
                    <div class="code" style="font-family:Consolas, 'Courier New', monospace; font-size:40px; line-height:46px; font-weight:700; color:#075E36; letter-spacing:10px; white-space:nowrap;">{{codigo}}</div>
                  </td>
                </tr>
              </table>
              <p style="margin:16px 0 0; font-size:13px; line-height:20px; color:#6B7A72; text-align:center;">{{validade}}</p>
            </td>
          </tr>
          <tr>
            <td class="px" style="padding:24px 34px 10px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#FFF9E8; border:1px solid #F1DCA0; border-radius:10px;">
                <tr>
                  <td width="34" valign="top" style="padding:14px 0 14px 14px; font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:16px; line-height:20px; font-weight:700; color:#8A6100;">!</td>
                  <td valign="top" style="padding:13px 14px 14px 8px; font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:13px; line-height:20px; color:#6B5200;">
                    <strong style="color:#5A4300;">Nunca compartilhe este código.</strong> O AudioFlow não pede seu código por e-mail, telefone ou chat.
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="px" style="padding:22px 34px 28px; border-top:1px solid #E6EFEA;">
              <p style="margin:0 0 6px; font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:13px; line-height:19px; color:#4A5D52;">
                <strong style="color:#12261B;">AudioFlow</strong> — sua música, no seu controle.
              </p>
              <p style="margin:0; font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:12px; line-height:18px; color:#7A8A80;">
                Se você não solicitou este código, ignore este e-mail com segurança.
              </p>
              <p style="margin:14px 0 0; font-family:'Segoe UI', Arial, Helvetica, sans-serif; font-size:11px; line-height:16px; color:#9AA8A0;">
                © 2026 AudioFlow. Todos os direitos reservados.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""

TEXT_EMAIL_TEMPLATE = """
{{titulo}}

{{saudacao}}

{{mensagem}}

Seu código: {{codigo}}

{{validade}}

Nunca compartilhe este código. O AudioFlow não pede seu código por e-mail, telefone ou chat.

AudioFlow — sua música, no seu controle.
Se você não solicitou este código, ignore este e-mail.
"""


# --- envio de código ------------------------------------------------------

def _send_code(email: str, purpose: str) -> str | None:
    now = time.time()
    with _connect() as conn:
        _cleanup(conn)
        last = conn.execute(
            "SELECT created_at FROM otp_codes WHERE email = ? ORDER BY id DESC LIMIT 1",
            (email,),
        ).fetchone()
        if last and now - float(last["created_at"]) < OTP_COOLDOWN_S:
            wait = int(OTP_COOLDOWN_S - (now - float(last["created_at"]))) + 1
            raise AuthError(f"Aguarde {wait}s para pedir outro código.", 429)
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM otp_codes WHERE email = ? AND created_at > ?",
            (email, now - 3600),
        ).fetchone()
        if count and int(count["n"]) >= OTP_MAX_PER_HOUR:
            raise AuthError("Muitos códigos pedidos. Tente novamente mais tarde.", 429)

        code = f"{secrets.randbelow(1_000_000):06d}"
        conn.execute(
            "INSERT INTO otp_codes(email, purpose, code_hash, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (email, purpose, _code_hash(email, purpose, code), now, now + OTP_TTL_S),
        )

    purpose_config = {
        "register": {
            "titulo": "Confirme seu e-mail | ÁudioFlow",
            "saudacao": "Olá! Bem-vindo ao ÁudioFlow.",
            "mensagem": "Recebemos seu cadastro. Use o código abaixo para confirmar seu e-mail e ativar sua conta.",
            "validade": f"Este código expira em {OTP_TTL_S // 60} minutos.",
        },
        "login": {
            "titulo": "Seu código de acesso | ÁudioFlow",
            "saudacao": "Olá! Recebemos uma solicitação de acesso à sua conta.",
            "mensagem": "Use o código abaixo para entrar no ÁudioFlow.",
            "validade": f"Este código expira em {OTP_TTL_S // 60} minutos.",
        },
        "reset": {
            "titulo": "Redefinição de senha | ÁudioFlow",
            "saudacao": "Olá! Recebemos uma solicitação para redefinir sua senha.",
            "mensagem": "Use o código abaixo para criar uma nova senha. Se não foi você, ignore este e-mail.",
            "validade": f"Este código expira em {OTP_TTL_S // 60} minutos.",
        },
    }
    cfg = purpose_config.get(purpose, purpose_config["login"])

    html = HTML_EMAIL_TEMPLATE.replace("{{titulo}}", cfg["titulo"])\
        .replace("{{saudacao}}", cfg["saudacao"])\
        .replace("{{mensagem}}", cfg["mensagem"])\
        .replace("{{codigo}}", " ".join(code))\
        .replace("{{validade}}", cfg["validade"])\
        .replace("{{botao_acao}}", "")

    text = TEXT_EMAIL_TEMPLATE.replace("{{titulo}}", cfg["titulo"])\
        .replace("{{saudacao}}", cfg["saudacao"])\
        .replace("{{mensagem}}", cfg["mensagem"])\
        .replace("{{codigo}}", " ".join(code))\
        .replace("{{validade}}", cfg["validade"])

    subject = cfg["titulo"]
    # IMPORTANTE: o e-mail e SEMPRE enviado. OTP_DEBUG apenas expoe o codigo
    # na resposta da API (util em dev/testes) e no log. Antes, o debug fazia
    # `return` antecipado e nenhum e-mail saia nunca.
    try:
        _send_email(email, subject, text, html)
    except AuthError:
        # Preserva a mensagem especifica (ex.: provedor nao configurado = 503).
        raise
    except Exception as exc:
        log.error("Falha ao enviar e-mail para %s (%s): %s", email, purpose, exc)
        raise AuthError(
            "Não foi possível enviar o e-mail agora. Tente novamente em instantes.",
            502,
        ) from exc

    if OTP_DEBUG:
        log.warning("OTP de %s (%s): %s", email, purpose, code)
        return code
    return None


# --- verificação de código ------------------------------------------------

def _verify_code(email: str, purpose: str, code: str) -> None:
    clean = re.sub(r"\D", "", code or "")
    if len(clean) != 6:
        raise AuthError("Digite o código de 6 dígitos.", 422)
    now = time.time()
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, code_hash, attempts, expires_at FROM otp_codes "
            "WHERE email = ? AND purpose = ? ORDER BY id DESC LIMIT 1",
            (email, purpose),
        ).fetchone()
        if not row:
            raise AuthError("Código não encontrado. Peça um novo.", 400)
        if float(row["expires_at"]) < now:
            conn.execute("DELETE FROM otp_codes WHERE id = ?", (row["id"],))
            raise AuthError("Código expirado. Peça um novo.", 400)
        if int(row["attempts"]) >= OTP_MAX_ATTEMPTS:
            raise AuthError("Muitas tentativas. Peça um novo código.", 429)
        if not hmac.compare_digest(
            row["code_hash"], _code_hash(email, purpose, clean)
        ):
            conn.execute(
                "UPDATE otp_codes SET attempts = attempts + 1 WHERE id = ?",
                (row["id"],),
            )
            raise AuthError("Código incorreto. Confira e tente novamente.", 400)
        conn.execute("DELETE FROM otp_codes WHERE email = ? AND purpose = ?", (email, purpose))


# --- operações ------------------------------------------------------------

def _get_user(email: str) -> sqlite3.Row | None:
    with _connect() as conn:
        return conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()


def _user_from_row(row: sqlite3.Row) -> User:
    return User(
        id=int(row["id"]),
        email=str(row["email"]),
        name=str(row["name"] or ""),
        verified=bool(row["verified"]),
        created_at=str(row["created_at"] or ""),
    )


def register(email: str, password: str, name: str = "") -> dict[str, Any]:
    mail = normalize_email(email)
    pwd = validate_password(password)
    display = re.sub(r"\s+", " ", (name or "").strip())[:60]
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    existing = _get_user(mail)
    if existing and existing["verified"]:
        raise AuthError("Este e-mail já tem conta. Faça login.", 409)

    salt, digest = _hash_password(pwd)
    with _connect() as conn:
        if existing:
            conn.execute(
                "UPDATE users SET name = ?, password_salt = ?, password_hash = ? "
                "WHERE email = ?",
                (display or existing["name"], salt, digest, mail),
            )
        else:
            conn.execute(
                "INSERT INTO users(email, name, password_salt, password_hash, "
                "verified, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                (mail, display, salt, digest, now),
            )
    debug = _send_code(mail, "register")
    return {
        "email": mail,
        "purpose": "register",
        "code_sent": True,
        "debug_code": debug,
    }


def login(email: str, password: str) -> dict[str, Any]:
    raw = (email or "").strip().lower()
    # Aceita o usuario admin (ex.: "vaca") no lugar do e-mail.
    if ADMIN_USER and raw == ADMIN_USER:
        mail = ADMIN_EMAIL
    else:
        mail = normalize_email(raw)
    row = _get_user(mail)
    if not row or not _verify_password(password or "", row["password_salt"], row["password_hash"]):
        raise AuthError("Usuário ou senha inválidos.", 401)

    # Admin entra direto, sem codigo por e-mail.
    if ADMIN_BYPASS_OTP and mail == ADMIN_EMAIL:
        with _connect() as conn:
            conn.execute(
                "UPDATE users SET last_login = ? WHERE email = ?",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), mail),
            )
        user = _user_from_row(row)
        return {"token": issue_token(user.id), "user": user.as_dict()}

    if not row["verified"]:
        debug = _send_code(mail, "register")
        return {
            "email": mail,
            "purpose": "register",
            "needs_verification": True,
            "code_sent": True,
            "debug_code": debug,
        }
    debug = _send_code(mail, "login")
    return {
        "email": mail,
        "purpose": "login",
        "otp_required": True,
        "code_sent": True,
        "debug_code": debug,
    }


def verify(email: str, code: str, purpose: str = "login") -> dict[str, Any]:
    mail = normalize_email(email)
    purpose = "register" if purpose == "register" else "login"
    _verify_code(mail, purpose, code)
    row = _get_user(mail)
    if not row:
        raise AuthError("Conta não encontrada.", 404)
    if purpose == "register":
        with _connect() as conn:
            conn.execute("UPDATE users SET verified = 1 WHERE email = ?", (mail,))
        row = _get_user(mail)
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET last_login = ? WHERE email = ?",
            (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), mail),
        )
    assert row is not None
    user = _user_from_row(row)
    return {"token": issue_token(user.id), "user": user.as_dict()}


def resend(email: str) -> dict[str, Any]:
    mail = normalize_email(email)
    row = _get_user(mail)
    if not row:
        raise AuthError("Conta não encontrada.", 404)
    purpose = "login" if row["verified"] else "register"
    debug = _send_code(mail, purpose)
    return {"email": mail, "purpose": purpose, "code_sent": True, "debug_code": debug}


def me(token: str) -> dict[str, Any]:
    uid = parse_token(token)
    if not uid:
        raise AuthError("Sessão expirada. Entre novamente.", 401)
    with _connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not row:
        raise AuthError("Conta não encontrada.", 404)
    return _user_from_row(row).as_dict()


# --- recuperação de senha -------------------------------------------------

def request_password_reset(email: str) -> dict[str, Any]:
    """Solicita código para redefinição de senha."""
    mail = normalize_email(email)
    row = _get_user(mail)
    if not row:
        return {"email": mail, "code_sent": True, "debug_code": None}
    if not row["verified"]:
        raise AuthError("Conta não verificada. Complete o cadastro primeiro.", 400)

    debug = _send_code(mail, "reset")
    return {"email": mail, "code_sent": True, "debug_code": debug}


def verify_reset_code(email: str, code: str) -> dict[str, Any]:
    """Verifica o código de reset e retorna token temporário para troca de senha."""
    mail = normalize_email(email)
    row = _get_user(mail)
    if not row:
        raise AuthError("Conta não encontrada.", 404)
    _verify_code(mail, "reset", code)

    payload = json.dumps(
        {"uid": int(row["id"]), "exp": int(time.time()) + 900, "type": "pwd_reset"},
        separators=(",", ":"),
    ).encode("utf-8")
    signature = hmac.new(SECRET.encode("utf-8"), payload, hashlib.sha256).digest()
    reset_token = _b64(payload) + "." + _b64(signature)

    return {"reset_token": reset_token}


def reset_password(reset_token: str, new_password: str) -> dict[str, Any]:
    """Redefine a senha usando o token de reset."""
    pwd = validate_password(new_password)

    try:
        body, sig = (reset_token or "").strip().split(".", 1)
        payload = _unb64(body)
        expected = hmac.new(SECRET.encode("utf-8"), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _unb64(sig)):
            raise AuthError("Token inválido.", 400)
        data = json.loads(payload.decode("utf-8"))
        if data.get("type") != "pwd_reset":
            raise AuthError("Token inválido.", 400)
        if int(data.get("exp", 0)) < time.time():
            raise AuthError("Token expirado. Solicite novo código.", 400)
        uid = int(data.get("uid") or 0)
    except Exception:
        raise AuthError("Token inválido.", 400)

    salt, digest = _hash_password(pwd)
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET password_salt = ?, password_hash = ? WHERE id = ?",
            (salt, digest, uid),
        )

    return {"ok": True, "message": "Senha alterada com sucesso. Faça login com a nova senha."}


__all__ = [
    "AuthError",
    "DB_PATH",
    "email_configured",
    "init_db",
    "issue_token",
    "login",
    "me",
    "normalize_email",
    "parse_token",
    "register",
    "resend",
    "verify",
    "request_password_reset",
    "verify_reset_code",
    "reset_password",
]