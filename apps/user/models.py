import datetime
import hashlib
import ipaddress
import re
import uuid

from django.conf import settings
from django.contrib.auth.models import AbstractUser, UserManager
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.translation import gettext_lazy as _
from safedelete.managers import SafeDeleteManager
from safedelete.models import SOFT_DELETE_CASCADE, SafeDeleteModel
from safedelete.queryset import SafeDeleteQueryset
from apps.core.themes import THEME_CHOICES
from .validators import validate_email_mx, validate_english_username


class UserQuerySet(SafeDeleteQueryset):
    @transaction.atomic
    def delete(self, force_policy=None):
        # Serialize bulk account removal with confirmation of community access.
        list(self.select_for_update().values_list("pk", flat=True))
        return super().delete(force_policy=force_policy)


class SafeDeleteUserManager(SafeDeleteManager, UserManager):
    _queryset_class = UserQuerySet


class User(AbstractUser, SafeDeleteModel):
    _safedelete_policy = SOFT_DELETE_CASCADE

    objects = SafeDeleteUserManager()

    @transaction.atomic
    def delete(self, *args, **kwargs):
        if self.pk is not None:
            type(self).objects.all_with_deleted().select_for_update().get(pk=self.pk)
        return super().delete(*args, **kwargs)

    class Meta:
        verbose_name = "Пользователь"
        verbose_name_plural = "Пользователи"
        constraints = [
            models.UniqueConstraint(
                fields=["email"],
                condition=models.Q(deleted__isnull=True),
                name="unique_active_user_email",
            ),
            models.UniqueConstraint(
                fields=["username"],
                condition=models.Q(deleted__isnull=True),
                name="unique_active_user_username",
            ),
        ]

    username = models.CharField(
        _("username"),
        max_length=150,
        help_text=_(
            "Required. 150 characters or fewer. English letters, digits and . _ - only."
        ),
        validators=[validate_english_username],
        error_messages={
            "unique": _("ERROR_USERNAME_ALREADY_IN_USE"),
        },
    )
    email = models.EmailField(
        error_messages={
            "unique": _("ERROR_EMAIL_ALREADY_IN_USE"),
        },
        validators=[validate_email_mx],
    )
    telegram = models.CharField(max_length=45, null=True, blank=True)
    discord = models.CharField(max_length=32, null=True, blank=True)
    openvk = models.CharField(max_length=45, null=True, blank=True)
    badges = models.CharField(max_length=255, null=True, blank=True)
    is_supporter = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name="Поддерживает проект",
        help_text="Автоматически отображать бейдж supporter в профиле.",
    )
    supporter_level = models.PositiveSmallIntegerField(
        choices=((1, "1 — синяя звезда"), (2, "2 — жёлтая звезда"), (3, "3 — красная звезда")),
        default=1,
        db_default=1,
        verbose_name="Уровень поддержки",
    )
    website = models.URLField(max_length=45, null=True, blank=True)
    description = models.CharField(
        max_length=255,
        default="Пользователь не оставил описание, но надеемся, что он крут",
        blank=True)
    profile_splash = models.CharField(max_length=255, null=True, blank=True)
    invited_by = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="invited_users",
    )
    avatar_id = models.PositiveIntegerField(null=True, blank=True)
    avatar_path = models.CharField(max_length=255, null=True, blank=True)
    totp_secret = models.CharField(max_length=32, null=True, blank=True)
    totp_enabled = models.BooleanField(default=False)
    last_username_change = models.DateTimeField(null=True, blank=True)
    theme = models.CharField(max_length=16, choices=THEME_CHOICES, null=True, blank=True)

    HOME_LAYOUT_RICH = "rich"
    HOME_LAYOUT_COMPACT = "compact"
    HOME_LAYOUT_CHOICES = (
        (HOME_LAYOUT_RICH, "Содержательная"),
        (HOME_LAYOUT_COMPACT, "Сокращённая"),
    )
    home_layout = models.CharField(
        max_length=16,
        choices=HOME_LAYOUT_CHOICES,
        default=HOME_LAYOUT_RICH,
        verbose_name="Вид главной страницы",
    )
    is_trusted = models.BooleanField(
        default=False,
        verbose_name="Доверенный автор",
        help_text="Заявки на публикацию и правку приложений/дистрибуций "
        "одобряются автоматически, но всё равно логируются и отправляются в Telegram",
    )

    def clean(self):
        super().clean()
        if self.username:
            validate_english_username(self.username)

    @property
    def avatar_url(self) -> str:
        if self.avatar_path:
            from apps.core.local import spire_media_url

            return spire_media_url(self.avatar_path)
        return "/staticfiles/img/noavatar_64.jpg"

    @property
    def badge_list(self):
        badges = [tag.strip() for tag in self.badges.split(";")] if self.badges else []
        if self.is_supporter and "supporter" not in badges:
            badges.append("supporter")
        return badges


class UserBan(SafeDeleteModel):
    _safedelete_policy = SOFT_DELETE_CASCADE

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    ip = models.GenericIPAddressField(
        "IP адрес", null=True, blank=True, db_index=True)
    reason = models.CharField("Причина", max_length=255)

    ban_by_ip = models.BooleanField("Блокировка по IP", default=False)
    is_permanent = models.BooleanField("Постоянная блокировка", default=False)
    expires_at = models.DateTimeField("Дата истечения", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Блокировка"
        verbose_name_plural = "Блокировки"

    def __str__(self):
        status = "Permanent" if self.is_permanent else f"Temp until {
            self.expires_at}"
        return f"Ban for {self.user.username} ({status}) - {self.reason}"


"""


this model stores EXCLUSIVELY temporary personal data,
which after a certain time (based on the RETENTION_ACTIVITY_LOG_DAYS variable), based on the GDPR policy


"""


class UserActivityLog(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="activity_logs")
    ip = models.GenericIPAddressField()
    action = models.CharField(max_length=100)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]
        verbose_name = "Журнал активности"
        verbose_name_plural = "Журналы активности"


class DevRequestsModel(SafeDeleteModel):
    _safedelete_policy = SOFT_DELETE_CASCADE

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="developer_status_requests",
    )
    github = models.URLField(max_length=128)
    mail = models.EmailField(max_length=128)
    about_you = models.TextField(max_length=1000)
    why_you_choose_us = models.TextField(max_length=250)

    class Meta:
        ordering = ["-id"]
        verbose_name = "Заявка на статус разработчика"
        verbose_name_plural = "Заявки на статус разработчика"


class BlacklistedUsername(SafeDeleteModel):
    _safedelete_policy = SOFT_DELETE_CASCADE

    word = models.CharField(
        max_length=50, verbose_name="Запрещённый юзернейм"
    )
    is_regex = models.BooleanField(
        default=False, verbose_name="Это регулярное выражение? (regex type)"
    )

    def __str__(self):
        return self.word

    class Meta:
        verbose_name = "Бан-ворд (юзернейм)"
        verbose_name_plural = "Бан-ворды (юзернеймы)"
        constraints = [
            models.UniqueConstraint(
                fields=["word"],
                condition=models.Q(deleted__isnull=True),
                name="unique_active_blacklisted_username_word",
            ),
        ]


class InviteToken(models.Model):
    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="invite_token")
    code = models.CharField(max_length=12, unique=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_expired(self):
        return timezone.now() > self.created_at + datetime.timedelta(hours=24)

    def refresh_code_if_expired(self):
        if not self.code or timezone.now() > self.created_at + \
                datetime.timedelta(hours=24):
            self.code = get_random_string(8)
            self.created_at = timezone.now()
            self.save()
        return self.code

    class Meta:
        verbose_name = "Токен приглашения"
        verbose_name_plural = "Токены приглашения"


class UserSession(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="active_sessions")
    session_key = models.CharField(max_length=40, unique=True)
    ip = models.GenericIPAddressField("IP адрес", null=True, blank=True)
    user_agent = models.CharField(
        "Браузер",
        max_length=255,
        null=True,
        blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_activity = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_activity"]
        verbose_name = "Активная сессия"
        verbose_name_plural = "Активные сессии"

    def __str__(self):
        return f"Сессия {self.user.username} ({self.ip})"


class NoSpamRule(models.Model):
    class RuleAction(models.TextChoices):
        BAN = "ban", "Бан"
        DELETE = "delete", "Удаление"
        LOG = "log", "Только лог"

    class MatchType(models.TextChoices):
        EMAIL_DOMAIN = "email_domain", "Домен email"
        EMAIL_REGEX = "email_regex", "Email regex"
        USERNAME_REGEX = "username_regex", "Username regex"
        IP_CIDR = "ip_cidr", "IP CIDR"
        USER_AGENT_REGEX = "user_agent_regex", "User-Agent regex"
        COUNTRY_CODE = "country_code", "Код страны"
        INVITE_PATTERN = "invite_pattern", "Паттерн invite"
        REQUEST_RATE_SIGNAL = "request_rate_signal", "Сигнал скорости запросов"
        USER_ID_RANGE = "user_id_range", "Диапазон ID пользователя"

    name = models.CharField("Название правила", max_length=120, unique=True)
    is_enabled = models.BooleanField("Включено", default=True, db_index=True)
    priority = models.PositiveIntegerField(
        "Приоритет",
        default=100,
        db_index=True,
        help_text="Чем меньше число, тем выше приоритет.",
    )
    entrypoints = models.CharField(
        "Точки входа",
        max_length=255,
        blank=True,
        default="",
        help_text="CSV: register,login,jwt_token,profile_update,profile_email,profile_username,dev_status",
    )
    action = models.CharField(
        "Действие",
        max_length=16,
        choices=RuleAction.choices,
        default=RuleAction.LOG,
    )
    match_type = models.CharField(
        "Тип фильтра",
        max_length=32,
        choices=MatchType.choices,
        db_index=True,
    )
    pattern = models.CharField(
        "Паттерн",
        max_length=255,
        blank=True,
        default="",
        help_text="Для диапазона ID: min:max, например 100:500",
    )
    payload = models.JSONField("Доп. настройки", default=dict, blank=True)
    reason_template = models.CharField(
        "Причина",
        max_length=255,
        default="noSpam rule matched",
    )
    ban_by_ip = models.BooleanField("Банить по IP", default=False)
    is_permanent = models.BooleanField("Перманентный бан", default=False)
    ban_duration_minutes = models.PositiveIntegerField(
        "Длительность бана (мин)",
        default=60,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["priority", "-id"]
        verbose_name = "noSpam правило"
        verbose_name_plural = "noSpam правила"
        indexes = [
            models.Index(fields=["is_enabled", "priority"]),
            models.Index(fields=["match_type", "is_enabled"]),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.match_type} -> {self.action})"

    def get_entrypoints(self) -> set[str]:
        if not self.entrypoints.strip():
            return set()
        return {item.strip() for item in self.entrypoints.split(",") if item.strip()}

    def applies_to_entrypoint(self, entrypoint: str) -> bool:
        configured = self.get_entrypoints()
        if not configured:
            return True
        return entrypoint in configured


class NoSpamEvent(models.Model):
    rule = models.ForeignKey(
        NoSpamRule,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="nospam_events",
    )
    entrypoint = models.CharField(max_length=32)
    action = models.CharField(
        max_length=16,
        choices=NoSpamRule.RuleAction.choices,
        default=NoSpamRule.RuleAction.LOG,
    )
    reason = models.CharField(max_length=255)
    ip = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    matched_value = models.CharField(max_length=255, blank=True, default="")
    context = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "noSpam событие"
        verbose_name_plural = "noSpam события"

    def __str__(self) -> str:
        return f"{self.entrypoint}: {self.action} ({self.reason})"


# oauth link between a lunastore user and a lunapassport identity
class LunaPassportLink(SafeDeleteModel):
    _safedelete_policy = SOFT_DELETE_CASCADE

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="passport_link",
    )
    sub = models.CharField(
        "Passport sub",
        max_length=255,
        unique=True,
        db_index=True,
        help_text="Stable identity from /oauth/userinfo (sub)",
    )
    sign_in = models.EmailField("Passport sign_in")
    passport_name = models.CharField(
        "Passport display name",
        max_length=255,
        blank=True,
        default="",
    )
    linked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Привязка LunaPassport"
        verbose_name_plural = "Привязки LunaPassport"

    def __str__(self) -> str:
        return f"{self.user_id}: {self.sign_in}"


class APISession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    refresh_jti = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)


class OIDCIdentity(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    issuer = models.URLField(max_length=255)
    subject = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["issuer", "subject"], name="unique_oidc_identity"),
        ]


class NetworkGateEntry(models.Model):
    class TargetType(models.TextChoices):
        IP = "ip", "IP адрес"
        CIDR = "cidr", "Подсеть (CIDR)"
        ASN = "asn", "ASN"
        COUNTRY = "country", "Код страны"

    class Action(models.TextChoices):
        ALLOW = "allow", "Белый список (пропускать)"
        REQUIRE_CAPTCHA = "require_captcha", "Требовать капчу (50%+)"
        REQUIRE_AUTH = "require_auth", "Требовать авторизацию (70%+)"
        BLOCK = "block", "Жёсткий блок (403)"

    class Source(models.TextChoices):
        MANUAL = "manual", "Вручную"
        AUTO_IP = "auto_ip", "Авто (IP)"
        AUTO_SUBNET = "auto_subnet", "Авто (подсеть)"
        AUTO_ASN = "auto_asn", "Авто (ASN)"

    target_type = models.CharField(
        "Тип цели",
        max_length=16,
        choices=TargetType.choices,
        db_index=True,
    )
    target_value = models.CharField("Значение цели", max_length=64, db_index=True)
    action = models.CharField(
        "Действие",
        max_length=24,
        choices=Action.choices,
        default=Action.REQUIRE_AUTH,
    )
    source = models.CharField(
        "Источник",
        max_length=24,
        choices=Source.choices,
        default=Source.MANUAL,
    )
    is_active = models.BooleanField("Активно", default=True, db_index=True)
    expires_at = models.DateTimeField("Истекает", null=True, blank=True, db_index=True)
    hit_count = models.PositiveIntegerField("Срабатываний", default=0)
    escalation_level = models.PositiveSmallIntegerField("Уровень эскалации", default=1)
    reason = models.CharField("Причина", max_length=255, blank=True, default="")
    meta = models.JSONField("Метаданные", default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Правило сетевого гейта"
        verbose_name_plural = "Правила сетевого гейта"
        constraints = [
            models.UniqueConstraint(
                fields=["target_type", "target_value", "action"],
                name="unique_network_gate_entry",
            ),
        ]
        indexes = [
            models.Index(fields=["is_active", "expires_at"]),
            models.Index(fields=["target_type", "target_value"]),
        ]

    @classmethod
    def normalize_target(cls, target_type: str, target_value: str) -> str:
        raw = str(target_value or "").strip()
        if not raw:
            raise ValidationError("Значение цели не может быть пустым.")
        if target_type == cls.TargetType.IP:
            try:
                return str(ipaddress.ip_address(raw))
            except ValueError as exc:
                raise ValidationError(f"Некорректный IP адрес: {raw}") from exc
        if target_type == cls.TargetType.CIDR:
            try:
                return str(ipaddress.ip_network(raw, strict=False))
            except ValueError as exc:
                raise ValidationError(f"Некорректная CIDR подсеть: {raw}") from exc
        if target_type == cls.TargetType.ASN:
            cleaned = re.sub(r"^AS", "", raw, flags=re.IGNORECASE).strip()
            if not cleaned.isdigit() or int(cleaned) <= 0:
                raise ValidationError(f"Некорректный ASN (ожидается число, например 45102 или AS45102): {raw}")
            return str(int(cleaned))
        if target_type == cls.TargetType.COUNTRY:
            cleaned = raw.upper()
            if len(cleaned) != 2 or not cleaned.isalpha():
                raise ValidationError(f"Некорректный 2-буквенный код страны ISO: {raw}")
            return cleaned
        return raw

    def clean(self) -> None:
        super().clean()
        self.target_value = self.normalize_target(self.target_type, self.target_value)

    def save(self, *args, **kwargs):
        self.target_value = self.normalize_target(self.target_type, self.target_value)
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.target_type}:{self.target_value} -> {self.action}"


class ScraperGateEvent(models.Model):
    class Decision(models.TextChoices):
        ALLOW = "allow", "Пропущен"
        CAPTCHA = "captcha", "Капча (50%+)"
        AUTH_WALL = "auth_wall", "Требуется вход (70%+)"
        BLOCK = "block", "Блокировка (403)"

    ip = models.GenericIPAddressField(db_index=True)
    subnet = models.CharField("Подсеть", max_length=64, blank=True, default="", db_index=True)
    asn = models.PositiveIntegerField("ASN", null=True, blank=True, db_index=True)
    asn_org = models.CharField("Организация ASN", max_length=255, blank=True, default="")
    country_code = models.CharField("Страна", max_length=8, blank=True, default="")
    score = models.PositiveSmallIntegerField("Подозрительность", default=0)
    decision = models.CharField(
        "Решение",
        max_length=24,
        choices=Decision.choices,
        default=Decision.ALLOW,
        db_index=True,
    )
    trigger_type = models.CharField("Триггер", max_length=64, blank=True, default="", db_index=True)
    mode = models.CharField("Режим", max_length=16, default="shadow")
    path = models.CharField("Путь", max_length=255, blank=True, default="")
    user_agent = models.CharField("User-Agent", max_length=255, blank=True, default="")
    entry = models.ForeignKey(
        NetworkGateEntry,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    details = models.JSONField("Детали", default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Событие анти-скрапинга"
        verbose_name_plural = "События анти-скрапинга"

    def __str__(self) -> str:
        return f"[{self.mode}] {self.ip} ({self.score}%) -> {self.decision}"
