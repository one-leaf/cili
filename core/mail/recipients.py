"""邮件发信的收件人放行规则（工具与接入端一致）。

放行条件（任一成立即可跳过审批）：

- 收件人为空；
- 全部是发信账号自己；
- 全部与发信账号同域名，且该域名不是公共邮箱域名（否则 me@gmail.com
  发给任意 ``*@gmail.com`` 都会直接放行）；
- 全部命中账号的 ``allowed_recipients``（fnmatch 通配符）；
- 全部在入站白名单 ``allowed_senders`` 内。

纯函数、只依赖 ``core.mail.accounts``，因此可以被权限子系统（``ToolGate``）
与工具共用；原先住在 ``core/tools/mail.py``。
"""

from __future__ import annotations

from core.mail.accounts import EmailConfig, address_allowed

# 公共邮箱域名不做「同域名免审批」
PUBLIC_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "qq.com", "foxmail.com", "163.com", "126.com",
    "yeah.net", "sina.com", "sina.cn", "sohu.com", "139.com", "189.cn",
    "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "icloud.com", "me.com", "protonmail.com", "proton.me", "gmx.com",
    "yandex.com", "mail.ru",
})


def domain_of(address: str) -> str:
    return address.rsplit("@", 1)[-1].strip().lower() if "@" in address else ""


def recipient_exempt(acc: EmailConfig, recipients: list[str]) -> bool:
    """发信是否免审批（收件人全在同一放行域内）。"""
    if not recipients:
        return True
    # 发给自己永远放行（公共域名也不该拦自寄）
    self_key = acc.email_address.strip().lower()
    if all(addr.strip().lower() == self_key for addr in recipients):
        return True
    sender_domain = domain_of(acc.email_address)
    if (
        sender_domain
        and sender_domain not in PUBLIC_MAIL_DOMAINS
        and all(domain_of(addr) == sender_domain for addr in recipients)
    ):
        return True
    if all(address_allowed(addr, acc.allowed_recipients) for addr in recipients):
        return True
    senders = {str(s).strip().lower() for s in acc.allowed_senders or ()}
    return all(addr.strip().lower() in senders for addr in recipients)
