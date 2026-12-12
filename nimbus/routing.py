"""Extract explicit entities and enforce mandatory evidence before answering."""
import re

from .search import NOTE


def route(text, pending, selected):
    query = text.lower()
    ticket = re.search(r"\bT(?:\d+|-[a-f0-9]{32})\b", text, re.I)
    draft = re.search(r"обращени|тикет|заявк", query) and re.search(
        r"подготов|состав|созда|создай|оформ|предлож|завед|отправ", query)
    edit = pending and re.search(r"измени|исправ|добавь|перепиши|уточни", query)
    service = next((name for pattern, name in [
        ("поиск|наход|search", "search"), ("вход|авторизац|auth|войти", "auth"),
        ("загруз|upload", "upload")] if re.search(pattern, query)), None)
    if NOTE.search(text):
        return [("search_knowledge", {"query": text})]
    if ticket:
        return [("get_ticket", {"ticket_id": "T" + ticket.group()[1:].lower()})]
    if draft or edit:
        previous = pending["body"] if edit else {}
        target = service or previous.get("service_id", "upload")
        subject = {"upload": "Загрузка файлов", "auth": "Вход", "search": "Поиск файлов"}[target]
        return [("propose_ticket", dict(service_id=target, subject=subject, description=text,
                                         priority=previous.get("priority", "P2")))]
    if re.search(r"\b(запомни|сохрани)\b", query):
        return [("remember", {"memory_key": "preference", "value": text})]
    if re.search(r"просил|помнишь|вспомни|личн\w* заметк|предпочита", query):
        return []
    status = service and re.search(r"сейчас|авари|сбой|статус|работает ли|инцидент", query)
    account = re.search(r"текущ|фактическ|у нас|наш[аеиу]?\b|мо[её]му|мо[йя]", query)
    rules = re.search(r"лимит|тарифе|ссылк|поддерж|правил|sso|доступен ли|можно|размер|корзин|истори|429|linux|клиент|миб|гиб|верси|очеред|срок", query)
    actions = []
    if status or account or (not rules and selected == "get_account"):
        actions.append(("get_account", {}))
    if status or (service and not rules and selected == "get_service_status"):
        actions.append(("get_service_status", {"service_id": service}))
    if rules or (not status and selected == "search_knowledge") or not actions and selected != "none":
        actions.append(("search_knowledge", {"query": text}))
    return actions
