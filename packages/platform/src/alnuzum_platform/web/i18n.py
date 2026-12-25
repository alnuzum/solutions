"""Texts of the pages in Russian and English. ``{name}`` placeholders are filled by the templates;
``{name:письмо|письма|писем}`` writes a count with its word in the right form (see ``fill``)."""

import string
from collections.abc import Mapping
from typing import Any, Final

LANGS: Final = ("ru", "en")

_T: dict[str, tuple[str, str]] = {
    "crumb": ("Открытые решения", "Open solutions"),
    "github": ("Код на GitHub", "Code on GitHub"),
    "stand": ("стенд", "stand"),
    "other_lang": ("English", "Русский"),
    "title": ("Подключите свою CRM", "Connect your CRM"),
    "lead": (
        "Решения Al-Nuzum работают на данных вашей CRM. Регистрация не нужна: подключение живёт в этом "
        "браузере, видно только ему и отключается одной кнопкой. Если 30 дней не открывать эту страницу, "
        "подключение отключится само и ключи будут стёрты.",
        "Al-Nuzum solutions work on the data of your CRM. No sign-up: a connection lives in this browser, "
        "only this browser sees it, and one button turns it off. If this page is not opened for 30 days, "
        "the connection turns itself off and its keys are erased.",
    ),
    # the home page in search results
    "about": (
        "Открытые решения Al-Nuzum для amoCRM, Kommo, Битрикс24, Zoho CRM и Odoo: заявка в сделку, голос "
        "менеджера в CRM, сверка договора, разбор почты, возврат клиентов. Демо без регистрации.",
        "Open solutions by Al-Nuzum for amoCRM, Kommo, Bitrix24, Zoho CRM and Odoo: orders into deals, voice "
        "notes into the CRM, contract checks, mail triage, win-back. Demos without sign-up.",
    ),
    "pick": ("Ваша CRM", "Your CRM"),
    "solutions": ("Решения на этой CRM", "Solutions on this CRM"),
    "yours": ("Ваши подключения", "Your connections"),
    "none_yet": ("Пока ничего не подключено.", "Nothing connected yet."),
    "open": ("Открыть", "Open"),
    "st_active": ("Подключено", "Connected"),
    "st_reauth_required": ("Подключите заново", "Reconnect needed"),
    "st_disabled": ("Отключено", "Disconnected"),
    "how_kept": ("Как хранятся ключи", "How keys are kept"),
    "how_kept_text": (
        "Токены и ключи шифруются (AES-256-GCM) и доступны только сессии этого браузера. Мы пишем в CRM "
        "только то, что вы запускаете сами, и ведём журнал каждой записи.",
        "Tokens and keys are encrypted (AES-256-GCM) and reachable only from this browser's session. We "
        "write into the CRM only what you start yourself, and every write is logged.",
    ),
    "oauth_note": (
        "Пароль от {crm} к нам не попадает: вы входите на сайте самой CRM.",
        "Your {crm} password never reaches us: you sign in on the CRM's own site.",
    ),
    "amocrm_text": (
        "Откроется окно amoCRM. Выберите в нём свой аккаунт и нажмите «Разрешить»: amoCRM заведёт в "
        "аккаунте интеграцию «Al-Nuzum» со своими ключами.",
        "An amoCRM window opens. Pick your account there and press «Allow»: amoCRM creates an «Al-Nuzum» "
        "integration in the account with keys of its own.",
    ),
    "amocrm_hint": (
        "Если «Разрешить» не нажимается, сначала выберите аккаунт в списке.",
        "If «Allow» does nothing, pick the account in the list first.",
    ),
    "kommo_text": (
        "Откроется окно Kommo: выберите аккаунт и нажмите «Allow».",
        "A Kommo window opens: pick the account and press «Allow».",
    ),
    "kommo_hint": (
        "Пока интеграция не опубликована в маркетплейсе Kommo, подключаются только аккаунты из её списка.",
        "Until the integration is published in the Kommo marketplace, only accounts on its list can connect.",
    ),
    "zoho_text": (
        "Откроется окно Zoho: войдите, отметьте согласие и нажмите «Accept».",
        "A Zoho window opens: sign in, tick the consent and press «Accept».",
    ),
    "zoho_hint": (
        "Сейчас подключаются организации дата-центра zoho.com.",
        "Organisations of the zoho.com data centre can connect now.",
    ),
    "bitrix24_text": (
        "Вставьте адрес входящего вебхука: Битрикс24 → Разработчикам → Другое → Входящий вебхук, "
        "права «CRM (crm)» и «Торговый каталог (catalog)»: без второго решения не увидят остатки товаров. "
        "Адрес содержит ключ: мы храним его зашифрованным и больше не показываем.",
        "Paste the address of an inbound webhook: Bitrix24 → Developer resources → Other → Inbound "
        "webhook, scopes «CRM (crm)» and «Trade catalog (catalog)»: without the second, solutions do not see "
        "product stock. The address holds a key: we keep it encrypted and never show it again.",
    ),
    "bitrix24_hint": (
        "Облачному Битрикс24 нужен платный тариф с подпиской «Маркетплейс». Коробочный подойдёт, если он "
        "доступен из интернета по https:// (порт 443) с действительным сертификатом.",
        "A cloud Bitrix24 needs a paid plan with the Market subscription. A self-hosted one will do if it is "
        "reachable from the internet over https:// (port 443) with a valid certificate.",
    ),
    "webhook": ("Адрес вебхука", "Webhook address"),
    "odoo_text": (
        "API-ключ: Настройки → Пользователи → ваш пользователь → «Безопасность» → «Новый API-ключ». "
        "Пароль не нужен, а ключ можно отозвать в любой момент.",
        "API key: Settings → Users → your user → «Security» → «New API key». No password needed, and the "
        "key can be revoked at any time.",
    ),
    "odoo_hint": (
        "Нужен внешний API: на Odoo Online он есть только на тарифе Custom; своя Odoo — любая с https.",
        "The external API is required: on Odoo Online only the Custom plan has it; your own Odoo works "
        "over https.",
    ),
    "odoo_url": ("Адрес Odoo", "Odoo address"),
    "odoo_db": ("База", "Database"),
    "odoo_login": ("Логин", "Login"),
    "odoo_key": ("API-ключ", "API key"),
    "connect": ("Подключить {crm}", "Connect {crm}"),
    "account": ("Аккаунт", "Account"),
    "connected_at": ("Подключено", "Connected"),
    "checked_at": ("Проверено", "Checked"),
    "state": ("Состояние", "Status"),
    "never": ("ещё нет", "not yet"),
    "check": ("Проверить подключение", "Check the connection"),
    "check_text": (
        "Создаст в CRM тестовую сделку с тегом e2e и даст ссылку на неё. "
        "Не больше {quota:записи|записей|записей} в CRM за сутки.",
        "Creates a test deal tagged e2e in the CRM and links to it. "
        "At most {quota:write|writes} into the CRM per 24 hours.",
    ),
    "deal_no": ("Сделка № {id}", "Deal #{id}"),
    "open_in": ("Открыть в {crm}", "Open in {crm}"),
    "last_check": ("Последняя проверка", "Last check"),
    "journal": ("Журнал записей в CRM", "Writes into the CRM"),
    "journal_empty": ("Записей ещё не было.", "No writes yet."),
    "w_ok": ("тестовая сделка № {id}", "test deal #{id}"),
    "w_fail": ("не записано: {why}", "not written: {why}"),
    "w_pending": ("пишется…", "writing…"),
    "w_lacks": ("на портале нет метода {method}", "the portal has no method {method}"),
    # a Bitrix24 portal without a method: the module it comes with (alnuzum_crm.bitrix24.lacked)
    "lacks_crm": (
        "В этом Битрикс24 нет нужной функции модуля CRM. Обновите на портале платформу и модуль CRM "
        "(администрирование, «Marketplace → Обновление платформы»), потом повторите.",
        "This Bitrix24 lacks a function of the CRM module. Update the platform and the CRM module on the "
        "portal (the platform update in its administrative section), then try again.",
    ),
    "lacks_catalog": (
        "В этом Битрикс24 нет нужной функции модуля «Торговый каталог». Обновите на портале платформу и "
        "этот модуль (администрирование, «Marketplace → Обновление платформы»), потом повторите.",
        "This Bitrix24 lacks a function of the Trade catalog module. Update the platform and this module on "
        "the portal (the platform update in its administrative section), then try again.",
    ),
    "lacks_rest": (
        "В этом Битрикс24 нет нужной функции REST API. Обновите на портале платформу (администрирование, "
        "«Marketplace → Обновление платформы»), потом повторите.",
        "This Bitrix24 lacks a function of the REST API. Update the platform of the portal (the platform "
        "update in its administrative section), then try again.",
    ),
    "lacks_method": (
        "Администратору портала: нет метода {method}",
        "For the administrator of the portal: no method {method}",
    ),
    "disconnect": ("Отключить", "Disconnect"),
    "disconnect_text": (
        "Ключи будут стёрты у нас. Саму интеграцию в CRM можно удалить там: {where}.",
        "The keys are erased on our side. The integration itself can be removed in the CRM: {where}.",
    ),
    "disconnect_yes": ("Да, отключить", "Yes, disconnect"),
    "where_amocrm": ("amoМаркет → Установленные → Al-Nuzum", "amoMarket → Installed → Al-Nuzum"),
    "where_kommo": ("Settings → Integrations → Al-Nuzum", "Settings → Integrations → Al-Nuzum"),
    "where_bitrix24": (
        "Разработчикам → Интеграции → ваш вебхук",
        "Developer resources → Integrations → your webhook",
    ),
    "where_zoho": (
        "токен мы отзываем сами, список — accounts.zoho.com → Connected Apps",
        "we revoke the token ourselves; the list is at accounts.zoho.com → Connected Apps",
    ),
    "where_odoo": ("Настройки → Пользователи → API-ключи", "Settings → Users → API keys"),
    "back": ("Все подключения", "All connections"),
    "reconnect": ("Подключить снова", "Connect again"),
    "why_auth": (
        "CRM не приняла ключи: похоже, доступ отозван. Подключите заново.",
        "The CRM refused the keys: access seems to be revoked. Connect again.",
    ),
    "why_crm_uninstalled": (
        "Интеграцию удалили в самой CRM, подключение отключено.",
        "The integration was removed in the CRM itself, the connection is off.",
    ),
    "why_replaced": (
        "Этот аккаунт подключён заново, действует новое подключение.",
        "This account was connected again; the new connection is in use.",
    ),
    "why_quota": (
        "Суточная квота исчерпана: не больше {quota:записи|записей|записей} в CRM за 24 часа.",
        "The daily quota is used up: at most {quota:write|writes} into the CRM per 24 hours.",
    ),
    "why_unavailable": (
        "CRM сейчас не отвечает. Попробуйте позже.",
        "The CRM does not answer right now. Try again later.",
    ),
    "why_rejected": (
        "CRM отказала в записи ({code}).",
        "The CRM refused the write ({code}).",
    ),
    "e_401_t": ("Сессия не найдена", "Session not found"),
    "e_401": (
        "Подключения живут в браузере, где их создали. Откройте страницу там или подключите CRM заново.",
        "Connections live in the browser that created them. Open the page there or connect the CRM again.",
    ),
    "e_403_t": ("Форма устарела", "The form has expired"),
    "e_403": ("Обновите страницу и повторите.", "Reload the page and try again."),
    "e_404_t": ("Не найдено", "Not found"),
    "e_404": ("Такой страницы или подключения нет.", "There is no such page or connection."),
    "e_state_t": ("Подключение не завершено", "The connection was not finished"),
    "e_state": (
        "Ссылка подключения устарела или открыта в другом браузере. Начните подключение заново.",
        "The connection link has expired or was opened in another browser. Start connecting again.",
    ),
    "e_denied": ("Доступ не выдан в окне CRM.", "Access was not granted in the CRM window."),
    "e_oauth": (
        "{crm} не выдала доступ. Попробуйте подключить ещё раз.",
        "{crm} did not grant access. Try connecting again.",
    ),
    "e_not_configured": (
        "Подключение {crm} на этом сервере не настроено.",
        "Connecting {crm} is not configured on this server.",
    ),
    "e_fill": ("Заполните все поля.", "Fill in every field."),
    "e_webhook": (
        "Это не адрес входящего вебхука Битрикс24. Он выглядит так: https://портал/rest/1/ключ/. Нужны "
        "https:// и публичное имя портала: http://, другой порт, IP-адрес и имя внутри сети не подойдут.",
        "This is not an inbound webhook address of Bitrix24. It looks like https://portal/rest/1/key/. It "
        "needs https:// and the public name of the portal: http://, another port, an IP address or a name "
        "inside a network will not do.",
    ),
    "e_webhook_refused": (
        "Битрикс24 не принял вебхук: проверьте адрес и права «CRM (crm)».",
        "Bitrix24 refused the webhook: check the address and the «CRM (crm)» scope.",
    ),
    "e_odoo_url": (
        "Адрес Odoo должен начинаться с https:// и быть доступен из интернета.",
        "The Odoo address must start with https:// and be reachable from the internet.",
    ),
    "e_odoo_refused": (
        "Odoo не принял базу, логин или API-ключ.",
        "Odoo refused the database, login or API key.",
    ),
    "e_unreachable": (
        "Не удалось связаться с CRM. Попробуйте позже.",
        "Could not reach the CRM. Try again later.",
    ),
    "e_busy_t": ("Слишком много запросов", "Too many requests"),
    "home": ("На главную", "Home"),
    # the Bitrix24 application
    "e_b24_t": ("Приложение Al-Nuzum", "The Al-Nuzum application"),
    "e_b24_open": (
        "Откройте приложение из меню своего Битрикс24: портал не подтвердил этот вход.",
        "Open the application from the menu of your Bitrix24: the portal did not confirm this visit.",
    ),
    "e_b24_closed": (
        "Портал не отвечает из интернета. Коробочный Битрикс24 должен открываться снаружи по https:// на "
        "порту 443, без перенаправления на другой адрес; адрес внутри сети не подойдёт.",
        "The portal does not answer from the internet. A self-hosted Bitrix24 must open from outside "
        "over https:// on port 443, without a redirect to another address; an address inside a network will "
        "not do.",
    ),
    "e_b24_cert": (
        "Сертификат портала не прошёл проверку: самоподписанный, просроченный или выданный на другое имя не "
        "подойдёт. Установите сертификат доверенного центра с полной цепочкой и повторите.",
        "The portal's certificate did not verify: a self-signed or expired one, or one for another name, "
        "will not do. Install a certificate of a trusted authority with its full chain and try again.",
    ),
    "e_b24_address": (
        "По этому адресу приложение не может работать с порталом. Коробочному Битрикс24 нужны https:// на "
        "порту 443 и публичное имя: http://, другой порт, IP-адрес и имя внутри сети не подойдут.",
        "The application cannot work with the portal at this address. A self-hosted Bitrix24 needs https:// "
        "on port 443 and a public name: http://, another port, an IP address or a name inside a network "
        "will not do.",
    ),
    "e_b24_box": (
        "Приложение работает только в облачном Битрикс24. Коробочный подключается входящим вебхуком: "
        "откройте решения в отдельной вкладке браузера и подключите Битрикс24 на главной странице.",
        "The application works in the cloud Bitrix24 only. A self-hosted one connects by an inbound webhook: "
        "open the solutions in a browser tab of their own and connect Bitrix24 on the home page.",
    ),
    "e_b24_other": (
        "Портал открыт не по тому адресу, под которым он зарегистрирован. Откройте приложение на {portal}.",
        "The portal is open at another address than it is registered with. Open the application at {portal}.",
    ),
    "e_b24_box_new": (
        "По этому адресу портала приложение не установлено. Если его устанавливали, открыв портал по "
        "другому адресу, откройте портал там. Если портал переехал или установка не завершилась, удалите "
        "приложение и установите его снова, открыв портал по этому адресу: для нового адреса это новая "
        "установка. Коробочному Битрикс24 для неё нужна действующая подписка «Маркетплейс».",
        "The application is not installed at this address of the portal. If it was installed with the portal "
        "open at another address, open the portal there. If the portal has moved or the installation was not "
        "finished, remove the application and install it again with the portal open at this address: for a "
        "new address it is a new installation. A self-hosted Bitrix24 needs an active Market subscription "
        "for it.",
    ),
    "e_b24_not_installed": (
        "Установка приложения на этом портале не завершена. Удалите приложение и установите его снова.",
        "The installation on this portal was not finished. Remove the application and install it again.",
    ),
    "e_b24_off": (
        "Приложение для Битрикс24 здесь не настроено.",
        "The Bitrix24 application is not set up here.",
    ),
    "b24_title": ("Al-Nuzum в вашем Битрикс24", "Al-Nuzum in your Bitrix24"),
    "b24_lead": (
        "Портал {portal} подключён к открытым решениям Al-Nuzum. Решения пишут в CRM с вашими правами: "
        "что вам не разрешено в Битрикс24, им тоже не разрешено. Подключение живёт в этом окне портала "
        "и стирается, когда приложение удаляют с портала.",
        "Portal {portal} is connected to the open solutions of Al-Nuzum. They write into the CRM with your "
        "own rights: what Bitrix24 does not allow you, it does not allow them. The connection lives in this "
        "window of the portal and is erased when the application is removed from the portal.",
    ),
    "b24_pick": ("Выберите решение", "Pick a solution"),
    "b24_conn": ("Подключение и журнал записей", "The connection and its journal"),
    "b24_about": (
        "Эта страница открывается внутри Битрикс24: установите приложение Al-Nuzum из Маркета Битрикс24 и "
        "откройте его из меню портала. Без приложения CRM подключается входящим вебхуком на главной.",
        "This page opens inside Bitrix24: install the Al-Nuzum application from the Bitrix24 Market and "
        "open it from the portal's menu. Without the application, connect the CRM by an inbound webhook "
        "on the home page.",
    ),
    "b24_nocookie_t": ("Браузер не хранит cookie во фрейме", "The browser keeps no cookies in frames"),
    "b24_nocookie": (
        "Ваш браузер не сохраняет cookie внутри окна портала, поэтому решение не узнает подключение. "
        "Откройте решения в отдельной вкладке и подключите Битрикс24 входящим вебхуком.",
        "Your browser keeps no cookies inside the portal's window, so the solution would not know the "
        "connection. Open the solutions in a tab of their own and connect Bitrix24 by an inbound webhook.",
    ),
    "b24_new_tab": ("Открыть в отдельной вкладке", "Open in a new tab"),
    "b24_install_t": ("Установка Al-Nuzum", "Installing Al-Nuzum"),
    "b24_install": (
        "Завершаем установку. Потом откройте Al-Nuzum в разделе «Приложения» меню портала.",
        "Finishing the installation. Then open Al-Nuzum in the Applications section of the portal's menu.",
    ),
    "b24_other_crm": (
        "Внутри Битрикс24 решения работают с порталом {portal}. Другую CRM подключите в отдельной вкладке: "
        "окно её входа не открывается внутри портала, а подключение там будет своё, отдельное от портала.",
        "Inside Bitrix24 the solutions work with portal {portal}. Connect another CRM in a tab of its own: "
        "its sign-in window does not open inside the portal, and the connection there is a separate one.",
    ),
    # footer: documents and support
    "f_privacy": ("Политика конфиденциальности", "Privacy policy"),
    "f_license": ("Лицензионное соглашение", "License agreement"),
    "f_support": ("Поддержка", "Support"),
}

CRM_NAMES: dict[str, tuple[str, str]] = {
    "amocrm": ("amoCRM", "amoCRM"),
    "kommo": ("Kommo", "Kommo"),
    "bitrix24": ("Битрикс24", "Bitrix24"),
    "zoho": ("Zoho CRM", "Zoho CRM"),
    "odoo": ("Odoo", "Odoo"),
}


def texts(lang: str) -> dict[str, str]:
    i = LANGS.index(lang)
    out = {key: pair[i] for key, pair in _T.items()}
    out.update({f"crm_{key}": pair[i] for key, pair in CRM_NAMES.items()})
    return counted(out)


def plural(n: int, forms: list[str] | tuple[str, ...]) -> str:
    """The form of a word after the number ``n``. Three forms are Russian: the one for 1, 21, 31…, the one for
    2–4, 22–24…, the one for 0, 5–20, 25–30… and the teens (письмо, письма, писем); two forms are English
    (letter, letters)."""
    n = abs(n)
    if len(forms) == 2:
        return forms[0] if n == 1 else forms[1]
    one, few, many = forms
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


class _Counts(string.Formatter):
    def format_field(self, value: Any, format_spec: str) -> str:
        if "|" not in format_spec:
            return format(value, format_spec)
        digits = "".join(ch for ch in str(value) if ch.isdigit())  # a number written «5 000» counts as 5000
        if isinstance(value, bool) or not digits:
            raise ValueError(f"a count is not a number: {value!r}")
        return f"{value} {plural(int(digits), format_spec.split('|'))}"


_COUNTS: Final = _Counts()


def fill(text: str, /, *args: Any, **kwargs: Any) -> str:
    """``str.format`` that also writes a count with its word: ``{n:письмо|письма|писем}`` gives «1 письмо»,
    «3 письма», «31 письмо», and the case is the text's own: «из {n:письма|писем|писем}» gives «из 31 письма»;
    ``{n:letter|letters}`` gives «1 letter», «31 letters»."""
    return _COUNTS.vformat(text, args, kwargs)


class Text(str):
    """A text of a page: its ``format`` is ``fill``, so the templates' ``t.key.format(n=…)`` writes counts."""

    __slots__ = ()

    def format(self, /, *args: Any, **kwargs: Any) -> str:
        return fill(self, *args, **kwargs)


def counted(found: Mapping[str, str]) -> dict[str, str]:
    """The texts with ``Text`` values, whose ``format`` writes counts with their words."""
    return {key: Text(value) for key, value in found.items()}


def pick_lang(accept_language: str | None) -> str:
    """Russian for ru/uz/kk/be readers, English for everyone else."""
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in ("ru", "uz", "kk", "be", "ky", "tg"):
            return "ru"
        if code:
            return "en"
    return "ru"


def percent(share: float, lang: str) -> str:
    """A share (0.985) as a reader writes it: one decimal at most and no ``.0``; Russian with a decimal
    comma and a non-breaking space before the sign (98,5 %), English without the space (98.5%)."""
    shown = f"{round(float(share) * 100, 1):.1f}".removesuffix(".0")
    if lang == "ru":
        return shown.replace(".", ",") + " %"
    return shown + "%"
