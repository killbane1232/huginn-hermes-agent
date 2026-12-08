import asyncio
import json
from uuid import uuid4
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from gateway.platforms.base import ExecApprovalPrompt
from hermes_huginn.adapter import HuginnAdapter
from hermes_huginn.client import HuginnClient, HuginnAPIError
from tools import clarify_gateway, slash_confirm

PEER = 'alice:signature'
AUTH = {'requester_id': PEER, 'approvers': [], 'chat_type': 'dm'}

@pytest.fixture
def adapter(config):
    a = HuginnAdapter(config)
    a._username = 'hermes'
    a._client = Mock(send_text=AsyncMock(return_value={'status': 'ok', 'message_id': 'card'}),
                     edit_message=AsyncMock(return_value={'status': 'ok', 'message_id': 'card'}))
    a._is_sender_authorized = Mock(return_value=True)
    a.handle_message = AsyncMock()
    return a


def press(card, index=0, **changes):
    data = {'from': 'alice', 'chat_id': PEER, 'text': '', 'msg_id': uuid4().hex,
            'reply_parameters': {'message_id': card['message_id']},
            'callback_query': {'data': list(card['actions'])[index], 'button_text': 'label'}}
    data.update(changes)
    return {'type': 'message', 'data': data}

async def clarify(adapter, multi=False):
    cid = uuid4().hex
    entry = clarify_gateway.register(cid, cid, 'Куда?', ['Север', 'Юг'], multi_select=multi, authority=AUTH)
    result = await adapter.send_clarify(PEER, 'Куда?', ['Север', 'Юг'], cid, cid)
    assert result.success and result.message_id == 'card'
    return entry, next(iter(adapter._cards.values()))

async def test_real_clarify_resolver_and_duplicate_tap(adapter):
    entry, card = await clarify(adapter)
    event = press(card, 1)
    await adapter._receive(event)
    await adapter._receive(event)
    assert entry.event.is_set() and entry.response == 'Юг'
    assert not adapter._cards
    adapter._client.edit_message.assert_awaited_once()
    assert adapter._client.edit_message.call_args.kwargs['reply_markup'] == {'inline_keyboard': []}
    adapter.handle_message.assert_not_awaited()

async def test_multiselect_rotates_token_and_ignores_old_page(adapter):
    entry, card = await clarify(adapter, True)
    stale = press(card, 0)
    await adapter._receive(stale)
    await adapter._receive(stale)
    assert card['selected'] == {0} and not entry.event.is_set()
    await adapter._receive(press(card, 1))
    await adapter._receive(press(card, 2))
    assert json.loads(entry.response) == ['Север', 'Юг']

async def test_other_keeps_waiter_for_text(adapter):
    entry, card = await clarify(adapter)
    await adapter._receive(press(card, 2))
    assert entry.awaiting_text and not entry.event.is_set() and not adapter._cards

async def test_callback_authentication_original_and_prompt_owner(adapter):
    entry, card = await clarify(adapter)
    await adapter._receive(press(card, reply_parameters={'message_id': 'forged'}))
    await adapter._receive(press(card, chat_id='mallory:signature', **{'from': 'mallory'}))
    adapter._is_sender_authorized.return_value = False
    await adapter._receive(press(card))
    assert not entry.event.is_set()
    adapter._is_sender_authorized.return_value = True
    entry.authority = {'requester_id': 'other:key', 'approvers': [], 'chat_type': 'dm'}
    await adapter._receive(press(card))
    assert not entry.event.is_set()
    adapter.handle_message.assert_not_awaited()

async def test_generic_callback_and_message_keyboard_reach_agent(adapter, incoming):
    incoming['data'].update(text='', callback_query={'data': 'move:north', 'button_text': 'Вперёд'}, reply_parameters={'message_id': 'menu'})
    await adapter._receive(incoming)
    event = adapter.handle_message.call_args.args[0]
    assert event.reply_to_message_id == 'menu'
    assert event.metadata['huginn_callback']['data'] == 'move:north'
    assert 'Вперёд' in event.text
    incoming['data'].pop('callback_query')
    incoming['data'].update(msg_id='menu', text='Map', reply_markup={'inline_keyboard': [[{'text': 'Go', 'callback_data': 'go'}]]})
    await adapter._receive(incoming)
    assert 'callback_data' in adapter.handle_message.call_args.args[0].text

async def test_model_pages_and_choice_use_existing_callbacks(adapter):
    selected = AsyncMock(return_value='done')
    selected.prompt_authority = AUTH
    await adapter.send_model_picker(PEER, [{'slug': 'p', 'name': 'Provider', 'models': [f'm{i}' for i in range(10)]}], 'm0', 'p', 's', selected)
    card = next(iter(adapter._cards.values()))
    await adapter._receive(press(card, 0))
    old = press(card, 0)
    await adapter._receive(press(card, 8))  # next page
    await adapter._receive(old)
    selected.assert_not_awaited()
    await adapter._receive(press(card, 1))
    selected.assert_awaited_once_with(PEER, 'm9', 'p')
    selected.reset_mock()
    await adapter.send_choice_picker(PEER, 'Pick', [{'label':'High','value':'high'}], 's', selected)
    await adapter._receive(press(next(iter(adapter._cards.values()))))
    selected.assert_awaited_once_with(PEER, 'high')

async def test_real_slash_confirm_resolver(adapter):
    handler = AsyncMock(return_value='confirmed')
    sid = uuid4().hex
    slash_confirm.register(sid, 'confirm', 'reset', handler, authority=AUTH)
    await adapter.send_slash_confirm(PEER, 'Reset?', 'Confirm', sid, 'confirm')
    event = press(next(iter(adapter._cards.values())))
    await adapter._receive(event)
    await adapter._receive(event)
    handler.assert_awaited_once_with('once')

async def test_approval_calls_scoped_resolver(adapter, monkeypatch):
    from tools import approval
    resolve = Mock(return_value=1)
    monkeypatch.setattr(approval, 'resolve_gateway_approval_card', resolve)
    prompt = ExecApprovalPrompt(PEER, 'session', 'Allow?', [('Once', 'once', 'primary'), ('Deny', 'deny', 'danger')], 'command', '', False, request_id='request')
    await adapter._send_exec_approval_prompt(prompt)
    await adapter._receive(press(next(iter(adapter._cards.values())), 1))
    resolve.assert_called_once_with('session', 'deny', 'request', actor_id=PEER, extra=adapter.config.extra)

async def test_poll_answers_while_worker_waits(adapter):
    entry, card = await clarify(adapter)
    adapter._running = True
    async def update(timeout):
        adapter._running = False
        return press(card)
    adapter._client.get_update = AsyncMock(side_effect=update)
    await asyncio.wait_for(adapter._poll(), 1)
    assert entry.event.is_set() and adapter._queue.empty()

async def test_send_markup_and_edit_http_contract():
    requests = []
    async def route(req):
        requests.append(req)
        return httpx.Response(200, json={'status': 'ok', 'message_id': 'm'})
    client = HuginnClient('http://bot.test', 'secret', transport=httpx.MockTransport(route))
    markup = {'inline_keyboard': [[{'text':'Go','callback_data':'go'}]]}
    try:
        await client.send_text(PEER, 'Menu', reply_markup=markup)
        await client.edit_message(PEER, 'm', text='New', reply_markup={'inline_keyboard':[]}, expected_revision=2, expected_revision_id='v2')
    finally:
        await client.close()
    assert json.loads(requests[0].content)['reply_markup'] == markup
    assert requests[1].method == 'PATCH' and requests[1].url.path == '/api/v1/messages/m'
    body = json.loads(requests[1].content)
    assert body['expected_revision'] == 2 and body['expected_revision_id'] == 'v2'
    assert body['chat_id'] == PEER and body['text'] == 'New'

async def test_failed_edit_keeps_previous_actions(adapter):
    entry, card = await clarify(adapter, True)
    original = card['token']
    adapter._client.edit_message.side_effect = HuginnAPIError('unavailable')
    with pytest.raises(HuginnAPIError):
        await adapter._receive(press(card))
    assert card['token'] == original and card['selected'] == set() and not entry.event.is_set()
