# ru/en strings for telegram logger (kept in code so tolgee pull won't overwrite them)

from __future__ import annotations

import json
from typing import Any

from .config import DEFAULT_LANGUAGE, get_logger_language, normalize_language

TRANSLATIONS: dict[str, dict[str, str]] = {
    "ru": {
        # Common labels
        "common.unknown": "Неизвестно",
        "common.none": "нет",
        "common.yes": "Да",
        "common.no": "Нет",
        "common.no_details": "Без подробностей",
        "common.system": "Система",
        "common.all_active_users": "Все активные пользователи",
        "common.permanent": "Навсегда",
        "common.until": "до {dt}",
        "common.deleted_app": "Удалённое приложение",
        "common.not_specified": "Не указана",

        # Field labels
        "field.actor": "Сотрудник",
        "field.moderator": "Модератор",
        "field.author": "Автор",
        "field.user": "Пользователь",
        "field.account": "Аккаунт",
        "field.reporter": "Отправитель",
        "field.target_user": "Кому",
        "field.issued_by": "Выдал",
        "field.app": "Приложение",
        "field.version": "Версия",
        "field.title": "Название",
        "field.section": "Раздел",
        "field.object": "Объект",
        "field.details": "Детали",
        "field.reason": "Причина",
        "field.description": "Описание",
        "field.status": "Статус",
        "field.origin": "Источник",
        "field.platforms": "Платформы",
        "field.rating": "Оценка",
        "field.ai_score": "ИИ-оценка",
        "field.flags": "Флаги",
        "field.review_text": "Текст отзыва",
        "field.ip": "IP-адрес",
        "field.ip_ban": "Бан по IP",
        "field.duration": "Срок",
        "field.count": "Количество",
        "field.role": "Роль",
        "field.github": "GitHub",
        "field.email": "Email",
        "field.about": "О себе",
        "field.http_code": "Код HTTP",
        "field.error": "Ошибка",
        "field.note": "Примечание",
        "field.setting": "Параметр",
        "field.old_value": "Было",
        "field.new_value": "Стало",
        "field.level": "Тип",
        "field.recipients": "Получатели",
        "field.message": "Сообщение",
        "field.rule": "Правило",
        "field.action": "Действие",
        "field.entrypoint": "Точка входа",
        "field.matched": "Совпадение",
        "field.filter": "Фильтр",
        "field.result": "Итог",
        "field.trigger": "Триггер",
        "field.source": "Способ",
        "field.language": "Язык",
        "field.admin_url": "URL админки",

        # Links
        "link.open_admin": "Открыть в админке",
        "link.open_request": "Открыть заявку в админке",
        "link.open_report": "Открыть жалобу в админке",
        "link.open_review": "Проверить отзыв в админке",
        "link.open_ban": "Открыть бан в админке",
        "link.open_user": "Открыть пользователя в админке",
        "link.open_list": "Открыть раздел в админке",
        "link.open_site": "На сайте",

        # Moderation: incoming requests
        "event.app_create_request": "Новая заявка: публикация приложения",
        "event.app_edit_request": "Новая заявка: правка приложения",
        "event.dist_create_request": "Новая заявка: новая версия",
        "event.dist_edit_request": "Новая заявка: правка версии",
        "event.dev_request_created": "Новая заявка на статус разработчика",

        # Moderation: decisions
        "event.request_approved_app_create": "Одобрена публикация приложения",
        "event.request_approved_app_edit": "Одобрена правка приложения",
        "event.request_approved_dist_create": "Одобрена новая версия",
        "event.request_approved_dist_edit": "Одобрена правка версии",
        "event.request_auto_approved_app_create": "Автоодобрение: публикация приложения",
        "event.request_auto_approved_app_edit": "Автоодобрение: правка приложения",
        "event.request_auto_approved_dist_create": "Автоодобрение: новая версия",
        "event.request_auto_approved_dist_edit": "Автоодобрение: правка версии",
        "event.request_rejected_app_create": "Отклонена публикация приложения",
        "event.request_rejected_app_edit": "Отклонена правка приложения",
        "event.request_rejected_dist_create": "Отклонена новая версия",
        "event.request_rejected_dist_edit": "Отклонена правка версии",
        "event.dev_request_approved": "Одобрена заявка на разработчика",
        "event.dev_request_rejected": "Отклонена заявка на разработчика",
        "note.trusted_auto_approved": "Доверенный автор — опубликовано без ручной проверки",

        # Reports
        "event.app_report_created": "Новая жалоба на приложение",
        "event.problem_report_created": "Новое сообщение о проблеме",
        "event.app_report_resolved": "Жалоба на приложение обработана",
        "event.app_report_dismissed": "Жалоба на приложение отклонена (ложная)",
        "event.problem_report_resolved": "Сообщение о проблеме закрыто",
        "event.problem_report_dismissed": "Сообщение о проблеме отклонено (ложное)",

        # Reviews & AI moderation
        "event.review_pending": "Отзыв отправлен на проверку",
        "event.review_approved": "Отзыв одобрен",
        "event.reviews_approved": "Одобрено отзывов: {count}",
        "event.review_rejected": "Отзыв отклонён и удалён",
        "event.reviews_rejected": "Отклонено и удалено отзывов: {count}",
        "event.review_ai_security_block": "ИИ-фильтр заблокировал попытку инъекции в отзыве",
        "event.ai_moderation_error": "Сбой OpenRouter при модерации отзывов",
        "note.ai_fallback_pending": "Новые текстовые отзывы временно направляются в ручную очередь",
        "note.review_manual_queue": "Ручная очередь модерации",
        "note.review_ai_disabled": "ИИ-модерация отключена",

        # Security & Users
        "event.user_banned": "Пользователь заблокирован",
        "event.users_unbanned": "Снята блокировка с пользователей: {count}",
        "event.ip_bans_removed": "Снят бан по IP (бан аккаунта сохранён): {count}",
        "event.user_2fa_disabled": "Принудительно отключена 2FA",
        "event.impersonation_started": "Вход под аккаунтом пользователя",
        "event.impersonation_ended": "Выход из аккаунта пользователя",
        "event.staff_login_success": "Вход сотрудника в систему",
        "event.staff_login_failed": "Неудачная попытка входа сотрудника",
        "event.nospam_shield_triggered": "Активирован режим защиты noSpam (Shield)",
        "event.nospam_rule_action": "Сработало правило noSpam",
        "event.nospam_mass_scan": "Выполнено массовое сканирование noSpam",
        "event.nospam_rules_enabled": "Включены правила noSpam: {count}",
        "event.nospam_rules_disabled": "Отключены правила noSpam: {count}",
        "event.app_access_changed": "Изменены права доступа к приложению",
        "event.user_registered": "Новый пользователь зарегистрировался",
        "note.shield_duration": "Блокировка на {minutes} мин.",
        "note.mass_scan_stats": "обработано: {processed}, забанено: {banned}, удалено: {deleted}, в лог: {logged}",

        # Admin & Trash
        "event.admin_created": "Создание в админке",
        "event.admin_updated": "Изменение в админке",
        "event.admin_deleted": "Удаление в админке",
        "event.admin_action": "Действие в админке",
        "event.trash_restored": "Восстановлено из корзины: {count}",
        "event.trash_hard_deleted": "Окончательно удалено из БД: {count}",

        # System
        "event.setting_changed": "Изменена настройка сайта",
        "event.broadcast_sent": "Отправлена рассылка уведомлений",
        "event.test_message": "Тестовое сообщение Telegram-логгера",
        "note.test_ok": "Доставка работает, ссылки и перевод настроены корректно.",

        # LogEntry JSON diff phrasing
        "diff.added": "Добавлено",
        "diff.added_obj": "Добавлено: {name} ({obj})",
        "diff.changed_fields": "Изменены поля: {fields}",
        "diff.changed_obj": "Изменено {name} ({obj}): {fields}",
        "diff.deleted_obj": "Удалено: {name} ({obj})",
    },
    "en": {
        # Common labels
        "common.unknown": "Unknown",
        "common.none": "none",
        "common.yes": "Yes",
        "common.no": "No",
        "common.no_details": "No details",
        "common.system": "System",
        "common.all_active_users": "All active users",
        "common.permanent": "Permanent",
        "common.until": "until {dt}",
        "common.deleted_app": "Deleted application",
        "common.not_specified": "Not specified",

        # Field labels
        "field.actor": "Staff",
        "field.moderator": "Moderator",
        "field.author": "Author",
        "field.user": "User",
        "field.account": "Account",
        "field.reporter": "Reporter",
        "field.target_user": "Target user",
        "field.issued_by": "Issued by",
        "field.app": "Application",
        "field.version": "Version",
        "field.title": "Title",
        "field.section": "Section",
        "field.object": "Object",
        "field.details": "Details",
        "field.reason": "Reason",
        "field.description": "Description",
        "field.status": "Status",
        "field.origin": "Origin",
        "field.platforms": "Platforms",
        "field.rating": "Rating",
        "field.ai_score": "AI score",
        "field.flags": "Flags",
        "field.review_text": "Review text",
        "field.ip": "IP address",
        "field.ip_ban": "IP ban",
        "field.duration": "Duration",
        "field.count": "Count",
        "field.role": "Role",
        "field.github": "GitHub",
        "field.email": "Email",
        "field.about": "About",
        "field.http_code": "HTTP code",
        "field.error": "Error",
        "field.note": "Note",
        "field.setting": "Setting",
        "field.old_value": "Before",
        "field.new_value": "After",
        "field.level": "Type",
        "field.recipients": "Recipients",
        "field.message": "Message",
        "field.rule": "Rule",
        "field.action": "Action",
        "field.entrypoint": "Entrypoint",
        "field.matched": "Matched",
        "field.filter": "Filter",
        "field.result": "Result",
        "field.trigger": "Trigger",
        "field.source": "Source",
        "field.language": "Language",
        "field.admin_url": "Admin URL",

        # Links
        "link.open_admin": "Open in Admin",
        "link.open_request": "Open request in Admin",
        "link.open_report": "Open report in Admin",
        "link.open_review": "Review in Admin",
        "link.open_ban": "Open ban in Admin",
        "link.open_user": "Open user in Admin",
        "link.open_list": "Open section in Admin",
        "link.open_site": "View on site",

        # Moderation: incoming requests
        "event.app_create_request": "New request: publish application",
        "event.app_edit_request": "New request: edit application",
        "event.dist_create_request": "New request: new release",
        "event.dist_edit_request": "New request: edit release",
        "event.dev_request_created": "New developer status request",

        # Moderation: decisions
        "event.request_approved_app_create": "Application publication approved",
        "event.request_approved_app_edit": "Application edit approved",
        "event.request_approved_dist_create": "New release approved",
        "event.request_approved_dist_edit": "Release edit approved",
        "event.request_auto_approved_app_create": "Auto-approved: publish application",
        "event.request_auto_approved_app_edit": "Auto-approved: edit application",
        "event.request_auto_approved_dist_create": "Auto-approved: new release",
        "event.request_auto_approved_dist_edit": "Auto-approved: edit release",
        "event.request_rejected_app_create": "Application publication rejected",
        "event.request_rejected_app_edit": "Application edit rejected",
        "event.request_rejected_dist_create": "New release rejected",
        "event.request_rejected_dist_edit": "Release edit rejected",
        "event.dev_request_approved": "Developer request approved",
        "event.dev_request_rejected": "Developer request rejected",
        "note.trusted_auto_approved": "Trusted author — published without manual review",

        # Reports
        "event.app_report_created": "New application report",
        "event.problem_report_created": "New problem report",
        "event.app_report_resolved": "Application report resolved",
        "event.app_report_dismissed": "Application report dismissed (false)",
        "event.problem_report_resolved": "Problem report resolved",
        "event.problem_report_dismissed": "Problem report dismissed (false)",

        # Reviews & AI moderation
        "event.review_pending": "Review queued for moderation",
        "event.review_approved": "Review approved",
        "event.reviews_approved": "Reviews approved: {count}",
        "event.review_rejected": "Review rejected and deleted",
        "event.reviews_rejected": "Reviews rejected and deleted: {count}",
        "event.review_ai_security_block": "AI filter blocked prompt injection in review",
        "event.ai_moderation_error": "OpenRouter error during review moderation",
        "note.ai_fallback_pending": "Incoming text reviews are temporarily routed to manual moderation",
        "note.review_manual_queue": "Manual moderation queue",
        "note.review_ai_disabled": "AI moderation is disabled",

        # Security & Users
        "event.user_banned": "User banned",
        "event.users_unbanned": "Users unbanned: {count}",
        "event.ip_bans_removed": "IP ban lifted (account ban kept): {count}",
        "event.user_2fa_disabled": "2FA force-disabled",
        "event.impersonation_started": "Signed in as user",
        "event.impersonation_ended": "Returned from user account",
        "event.staff_login_success": "Staff sign-in",
        "event.staff_login_failed": "Failed staff sign-in attempt",
        "event.nospam_shield_triggered": "noSpam Shield mode activated",
        "event.nospam_rule_action": "noSpam rule triggered",
        "event.nospam_mass_scan": "noSpam mass scan applied",
        "event.nospam_rules_enabled": "noSpam rules enabled: {count}",
        "event.nospam_rules_disabled": "noSpam rules disabled: {count}",
        "event.app_access_changed": "Application access updated",
        "event.user_registered": "New user registered",
        "note.shield_duration": "Blocked for {minutes} min",
        "note.mass_scan_stats": "processed: {processed}, banned: {banned}, deleted: {deleted}, logged: {logged}",

        # Admin & Trash
        "event.admin_created": "Admin create",
        "event.admin_updated": "Admin update",
        "event.admin_deleted": "Admin delete",
        "event.admin_action": "Admin action",
        "event.trash_restored": "Restored from trash: {count}",
        "event.trash_hard_deleted": "Permanently deleted from DB: {count}",

        # System
        "event.setting_changed": "Site setting changed",
        "event.broadcast_sent": "Notification broadcast sent",
        "event.test_message": "Telegram logger test message",
        "note.test_ok": "Delivery works; links and translations are configured properly.",

        # LogEntry JSON diff phrasing
        "diff.added": "Added",
        "diff.added_obj": "Added: {name} ({obj})",
        "diff.changed_fields": "Changed fields: {fields}",
        "diff.changed_obj": "Changed {name} ({obj}): {fields}",
        "diff.deleted_obj": "Deleted: {name} ({obj})",
    },
}

MODEL_NAMES: dict[str, dict[str, str]] = {
    "ru": {
        "application": "Приложение",
        "distribution": "Дистрибуция",
        "appcreaterequests": "Заявка на приложение",
        "appeditrequests": "Заявка на правку приложения",
        "distributioncreaterequests": "Заявка на дистрибуцию",
        "distributioneditrequests": "Заявка на правку дистрибуции",
        "appreportrequests": "Жалоба на приложение",
        "problemreportrequests": "Сообщение о проблеме",
        "review": "Отзыв",
        "pendingreview": "Отзыв на проверке",
        "category": "Категория",
        "homecategoryblock": "Блок категории на главной",
        "badge": "Бейдж",
        "platform": "Платформа",
        "collection": "Коллекция",
        "collectionfavorite": "Избранная коллекция",
        "applicationaccess": "Права доступа к приложению",
        "user": "Пользователь",
        "userban": "Блокировка пользователя",
        "devrequestsmodel": "Заявка на разработчика",
        "blacklistedusername": "Запрещённый ник",
        "invitetoken": "Инвайт-токен",
        "nospamrule": "Правило noSpam",
        "nospamevent": "Событие noSpam",
        "lunapassportlink": "Привязка LunaPassport",
        "oidcidentity": "OIDC-профиль",
        "useractivitylog": "Журнал активности",
        "banner": "Баннер",
        "legaldocument": "Правовой документ",
        "group": "Группа прав",
    },
    "en": {
        "application": "Application",
        "distribution": "Distribution",
        "appcreaterequests": "App publish request",
        "appeditrequests": "App edit request",
        "distributioncreaterequests": "Release publish request",
        "distributioneditrequests": "Release edit request",
        "appreportrequests": "App report",
        "problemreportrequests": "Problem report",
        "review": "Review",
        "pendingreview": "Pending review",
        "category": "Category",
        "homecategoryblock": "Home category block",
        "badge": "Badge",
        "platform": "Platform",
        "collection": "Collection",
        "collectionfavorite": "Favorite collection",
        "applicationaccess": "Application access",
        "user": "User",
        "userban": "User ban",
        "devrequestsmodel": "Developer request",
        "blacklistedusername": "Blacklisted username",
        "invitetoken": "Invite token",
        "nospamrule": "noSpam rule",
        "nospamevent": "noSpam event",
        "lunapassportlink": "LunaPassport link",
        "oidcidentity": "OIDC identity",
        "useractivitylog": "Activity log",
        "banner": "Banner",
        "legaldocument": "Legal document",
        "group": "Permission group",
    },
}

APP_REPORT_REASONS: dict[str, dict[str, str]] = {
    "ru": {
        "1": "Вредоносное ПО",
        "2": "Неверные данные или не работает",
        "3": "Другое",
    },
    "en": {
        "1": "Malware",
        "2": "Incorrect info or broken",
        "3": "Other",
    },
}

ACCESS_ROLES: dict[str, dict[str, str]] = {
    "ru": {
        "owner": "Владелец",
        "admin": "Администратор",
        "editor": "Редактор",
        "none": "Нет доступа",
    },
    "en": {
        "owner": "Owner",
        "admin": "Admin",
        "editor": "Editor",
        "none": "No access",
    },
}

REQUEST_ORIGINS: dict[str, dict[str, str]] = {
    "ru": {
        "owner": "владелец",
        "admin": "администратор приложения",
        "editor": "редактор приложения",
        "community": "сообщество",
    },
    "en": {
        "owner": "owner",
        "admin": "app admin",
        "editor": "app editor",
        "community": "community",
    },
}

NOSPAM_ACTIONS: dict[str, dict[str, str]] = {
    "ru": {
        "log": "Только лог",
        "ban": "Бан",
        "delete": "Удаление",
    },
    "en": {
        "log": "Log only",
        "ban": "Ban",
        "delete": "Delete",
    },
}

SHIELD_TRIGGERS: dict[str, dict[str, str]] = {
    "ru": {
        "ip": "Флуд с IP",
        "email_domain": "Флуд по домену email",
        "user_agent": "Повторяющийся User-Agent",
    },
    "en": {
        "ip": "IP burst",
        "email_domain": "Email domain burst",
        "user_agent": "Repeated User-Agent",
    },
}

REGISTRATION_SOURCES: dict[str, dict[str, str]] = {
    "ru": {
        "site": "Регистрация на сайте",
        "lunapassport": "LunaPassport OAuth",
    },
    "en": {
        "site": "Website sign-up",
        "lunapassport": "LunaPassport OAuth",
    },
}


def resolve_lang(lang: str | None = None) -> str:
    if lang is None:
        return get_logger_language()
    return normalize_language(lang)


def t(key: str, lang: str | None = None, **kwargs: Any) -> str:
    active_lang = resolve_lang(lang)
    catalog = TRANSLATIONS.get(active_lang, TRANSLATIONS[DEFAULT_LANGUAGE])
    template = catalog.get(key) or TRANSLATIONS[DEFAULT_LANGUAGE].get(key, key)
    if kwargs:
        try:
            return template.format(**kwargs)
        except Exception:
            return template
    return template


def translate_model_name(model_name: str, fallback: str = "", lang: str | None = None) -> str:
    active_lang = resolve_lang(lang)
    slug = str(model_name or "").lower()
    mapping = MODEL_NAMES.get(active_lang, MODEL_NAMES[DEFAULT_LANGUAGE])
    if slug in mapping:
        return mapping[slug]
    if fallback:
        return str(fallback).capitalize()
    return t("common.unknown", active_lang)


def translate_choice(mapping: dict[str, dict[str, str]], code: Any, lang: str | None = None) -> str:
    active_lang = resolve_lang(lang)
    key = str(code or "").strip().lower()
    localized = mapping.get(active_lang, mapping[DEFAULT_LANGUAGE])
    return localized.get(key) or localized.get(str(code or "").strip()) or str(code or t("common.unknown", active_lang))


def humanize_change_message(raw_message: str, lang: str | None = None) -> str:
    # parse django json change_message into readable text
    active_lang = resolve_lang(lang)
    text = str(raw_message or "").strip()
    if not text:
        return t("common.no_details", active_lang)

    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None

        if isinstance(parsed, list):
            parts: list[str] = []
            for item in parsed:
                if not isinstance(item, dict):
                    parts.append(str(item))
                    continue
                if "added" in item:
                    added = item["added"]
                    if isinstance(added, dict) and added.get("name") and added.get("object"):
                        parts.append(t(
                            "diff.added_obj",
                            active_lang,
                            name=added["name"],
                            obj=added["object"],
                        ))
                    else:
                        parts.append(t("diff.added", active_lang))
                elif "changed" in item:
                    changed = item["changed"]
                    fields = ", ".join(str(f) for f in (changed.get("fields") or []))
                    if changed.get("name") and changed.get("object"):
                        parts.append(t(
                            "diff.changed_obj",
                            active_lang,
                            name=changed["name"],
                            obj=changed["object"],
                            fields=fields or t("common.no_details", active_lang),
                        ))
                    elif fields:
                        parts.append(t("diff.changed_fields", active_lang, fields=fields))
                elif "deleted" in item:
                    deleted = item["deleted"]
                    if isinstance(deleted, dict) and deleted.get("name") and deleted.get("object"):
                        parts.append(t(
                            "diff.deleted_obj",
                            active_lang,
                            name=deleted["name"],
                            obj=deleted["object"],
                        ))
            if parts:
                return "; ".join(parts)

    return text
