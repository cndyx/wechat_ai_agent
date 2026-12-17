from unittest.mock import Mock

import pytest

from agent_bridge.models import Attachment
from agent_bridge.relay.service import accept
from tests.helpers import group_event, raw


@pytest.mark.parametrize('initial,latest,expected', [
    ('缩略图', '图片', '图片'), ('图片', '原图', '原图'), (None, '图片', '图片'),
    ('图片', '缩略图', '图片'), ('缩略图', None, '缩略图'), ('原图', None, '原图')])
@pytest.mark.parametrize('silent', [False, True])
async def test_group_photo_uses_best_available_image_at_submission(service, initial, latest, expected, silent):
    def result(level):
        if not level:
            return '[图片：本地缓存不可用]', ()
        return f'[{level}]', (Attachment('image', '7.jpg', f'{level}/7.jpg'),)

    service.media = Mock()
    service.media.prepare.side_effect = [result(initial), result(latest)]
    await service.handle(group_event(service, '装车照片'))
    photo = accept(raw(username='test@chatroom', type='图片', content='private-xml', local_id=7),
                   service.sources, service.self_id, service.settings.account)
    await service.handle(photo)
    assert service.media.prepare.call_count == 1 and not service.adapter.calls
    if silent:
        service.group_deadlines[photo[1]] = 0
        await service.handle(await service.next_event())
    else:
        await service.handle(group_event(service, '/ai 核对'))

    calls = service.media.prepare.call_args_list
    assert len(calls) == (1 if initial == '原图' else 2)
    assert calls[0] == calls[-1] and calls[-1].args[2]['kind'] == '图片'
    request = service.adapter.calls[0][1]
    assert request.input_attachments == result(expected)[1]
    assert '装车照片' in request.prompt and f'[{expected}]' in request.prompt
    assert all(token not in request.prompt for token in ('pending_media', 'private-xml', photo[0], '7.jpg'))
