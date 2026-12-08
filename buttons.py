"""Native Huginn prompt cards backed by Hermes' existing resolvers."""

from __future__ import annotations

import json
from uuid import uuid4

from gateway.platforms.base import SendResult

from .client import HuginnAPIError


class HuginnButtonsMixin:
    def _keyboard(self, card, options):
        token = uuid4().hex[:16]
        card.update(token=token, actions={})
        rows = []
        for index, (label, action) in enumerate(options):
            data = f"h:{token}:{index}"
            card["actions"][data] = action
            rows.append([{"text": str(label), "callback_data": data}])
        return {"inline_keyboard": rows}

    async def _send_card(self, chat_id, text, kind, options, **state):
        card = dict(chat_id=chat_id, text=text, kind=kind, **state)
        markup = self._keyboard(card, options)
        result = await self.send(chat_id, text, metadata={"reply_markup": markup})
        if result.success and result.message_id:
            card["message_id"] = result.message_id
            self._cards[card["token"]] = card
            while len(self._cards) > 1024:
                self._cards.popitem(last=False)
        elif result.success:
            return SendResult(success=False, error="Buttons require a Bot API returning message_id")
        return result

    async def _replace_card(self, card, text, options):
        # Stage a fresh token. Late taps from a previous page cannot select a
        # different action at the same row/column of the edited keyboard.
        updated = dict(card)
        markup = self._keyboard(updated, options)
        result = await self._client.edit_message(card["chat_id"], card["message_id"], text=text, reply_markup=markup)
        self._cards.pop(card["token"], None)
        card.update(updated, text=text)
        self._cards[card["token"]] = card
        return result

    async def _retire_card(self, card, notice):
        self._cards.pop(card["token"], None)
        try:
            await self._client.edit_message(card["chat_id"], card["message_id"],
                                            text=card["text"] + "\n\n" + notice,
                                            reply_markup={"inline_keyboard": []})
        except (HuginnAPIError, ValueError):
            # The resolver has already committed. Never resolve a second time
            # just because the cosmetic keyboard removal failed.
            pass

    async def send_clarify(self, chat_id, question, choices, clarify_id, session_key, metadata=None):
        if not choices:
            return await super().send_clarify(chat_id, question, choices, clarify_id, session_key, metadata)
        from tools.clarify_gateway import get_pending
        entry = get_pending(clarify_id)
        options = [(str(choice), ("select", i)) for i, choice in enumerate(choices)]
        multi = bool(entry and entry.multi_select)
        if multi:
            options.append(("Готово", ("done", None)))
        options.append(("Другой ответ", ("other", None)))
        return await self._send_card(chat_id, "❓ " + question, "clarify", options,
                                     clarify_id=clarify_id, session_key=session_key,
                                     entry=entry, choices=list(choices), selected=set(), multi=multi)

    async def retire_clarify_card(self, clarify_id, notice):
        for card in list(self._cards.values()):
            if card.get("clarify_id") == clarify_id:
                await self._retire_card(card, notice)

    async def _send_exec_approval_prompt(self, prompt):
        options = [(label, choice) for label, choice, _ in prompt.actions]
        return await self._send_card(prompt.chat_id, prompt.text, "approval", options,
                                     session_key=prompt.session_key, request_id=prompt.request_id)

    async def send_slash_confirm(self, chat_id, title, message, session_key, confirm_id, metadata=None):
        return await self._send_card(chat_id, title + "\n\n" + message, "confirm",
                                     [("Разрешить один раз", "once"), ("Всегда разрешать", "always"), ("Отмена", "cancel")],
                                     session_key=session_key, confirm_id=confirm_id)

    async def send_choice_picker(self, chat_id, title, choices, session_key, on_choice_selected, metadata=None):
        return await self._send_card(chat_id, title, "choice",
                                     [(str(c.get("label") or c.get("value")), str(c.get("value", ""))) for c in choices],
                                     callback=on_choice_selected, session_key=session_key)

    async def send_model_picker(self, chat_id, providers, current_model, current_provider,
                                session_key, on_model_selected, metadata=None):
        options = [(str(p.get("name") or p["slug"]), ("provider", i)) for i, p in enumerate(providers)]
        options.append(("Отмена", ("cancel", None)))
        return await self._send_card(chat_id, f"Модель: {current_model}\nПровайдер: {current_provider}",
                                     "model", options, providers=providers, callback=on_model_selected,
                                     session_key=session_key)

    async def _model_page(self, card, provider_index, page):
        provider = card["providers"][provider_index]
        models = provider.get("models", [])
        page = max(0, min(page, max(0, (len(models) - 1) // 8)))
        options = [(str(model), ("model", provider_index, str(model))) for model in models[page * 8:(page + 1) * 8]]
        if page:
            options.append(("Назад", ("page", provider_index, page - 1)))
        if (page + 1) * 8 < len(models):
            options.append(("Далее", ("page", provider_index, page + 1)))
        options.append(("Провайдеры", ("back", None)))
        options.append(("Отмена", ("cancel", None)))
        await self._replace_card(card, "Выберите модель: " + str(provider.get("name") or provider["slug"]), options)

    async def _handle_button(self, data):
        async with self._button_lock:
            return await self._handle_button_locked(data)

    async def _handle_button_locked(self, data):
        query = data["callback_query"]
        value = query["data"]
        if not value.startswith("h:"):
            return False
        parts = value.split(":")
        if len(parts) != 3:
            return True
        card = self._cards.get(parts[1])
        if not card or value not in card["actions"]:
            return True
        reply = data.get("reply_parameters")
        if not isinstance(reply, dict) or reply.get("message_id") != card["message_id"]:
            return True
        actor = data.get("chat_id", "")  # Authenticated full peer key, never the display login.
        if ":" not in actor or actor.split(":", 1)[0] != data.get("from"):
            return True
        group = ":" not in card["chat_id"]
        if not group and actor != card["chat_id"]:
            return True
        if self._is_sender_authorized(actor, "group" if group else "dm", card["chat_id"]) is not True:
            return True
        from gateway.approval_actor import approval_refusal, clarify_refusal, picker_refusal, slash_confirm_refusal
        action, kind = card["actions"][value], card["kind"]
        extra = self.config.extra
        if kind == "clarify":
            from tools.clarify_gateway import get_pending, mark_awaiting_text, resolve_gateway_clarify
            entry = get_pending(card["clarify_id"])
            if entry is not card["entry"] or entry is None:
                await self._retire_card(card, "Вопрос уже закрыт")
                return True
            if clarify_refusal(card["clarify_id"], actor, extra=extra):
                return True
            operation, index = action
            if operation == "other":
                mark_awaiting_text(card["clarify_id"])
                await self._retire_card(card, "Введите ответ сообщением")
                return True
            if card["multi"] and operation == "select":
                selected = set(card["selected"])
                selected.symmetric_difference_update({index})
                options = [(('✓ ' if i in selected else '') + str(c), ("select", i)) for i, c in enumerate(card["choices"])]
                options += [("Готово", ("done", None)), ("Другой ответ", ("other", None))]
                await self._replace_card(card, card["text"], options)
                card["selected"] = selected
                return True
            if operation == "done":
                if not card["selected"]:
                    return True
                response = json.dumps([card["choices"][i] for i in sorted(card["selected"])], ensure_ascii=False)
            else:
                response = str(card["choices"][index])
            resolved = resolve_gateway_clarify(card["clarify_id"], response)
            await self._retire_card(card, "Ответ: " + response if resolved else "Вопрос уже закрыт")
        elif kind == "approval":
            if approval_refusal(card["session_key"], actor, extra=extra, request_id=card["request_id"], choice=action):
                return True
            from tools.approval import resolve_gateway_approval_card
            count = resolve_gateway_approval_card(card["session_key"], action, card["request_id"], actor_id=actor, extra=extra)
            await self._retire_card(card, "Решение принято" if count else "Запрос уже закрыт")
        elif kind == "confirm":
            if slash_confirm_refusal(card["session_key"], card["confirm_id"], actor, extra=extra):
                return True
            from tools.slash_confirm import resolve
            self._cards.pop(card["token"], None)
            result = await resolve(card["session_key"], card["confirm_id"], action)
            await self._retire_card(card, result or "Запрос закрыт")
        elif kind in {"choice", "model"}:
            if picker_refusal(card["callback"], actor, extra=extra):
                return True
            if kind == "model":
                operation = action[0]
                if operation == "provider":
                    await self._model_page(card, action[1], 0)
                    return True
                if operation == "page":
                    await self._model_page(card, action[1], action[2])
                    return True
                if operation == "back":
                    options = [(str(p.get("name") or p["slug"]), ("provider", i)) for i, p in enumerate(card["providers"])]
                    await self._replace_card(card, "Выберите провайдера", options + [("Отмена", ("cancel", None))])
                    return True
                if operation == "cancel":
                    await self._retire_card(card, "Отменено")
                    return True
            self._cards.pop(card["token"], None)  # Claim before an awaited handler.
            if kind == "model":
                result = await card["callback"](card["chat_id"], action[2], card["providers"][action[1]]["slug"])
            else:
                result = await card["callback"](card["chat_id"], action)
            await self._retire_card(card, str(result or "Выбор сохранён"))
        return True
