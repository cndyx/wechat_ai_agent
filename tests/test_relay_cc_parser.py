import pytest

from agent_bridge.relay.cc import split_copies


@pytest.mark.parametrize('example', [
    '`[[CC:示例]]内容[[/CC]]`',
    '``代码内有 ` 和 [[CC:示例]]内容[[/CC]]``',
    '```[[CC:示例]]内容[[/CC]]```',
    '```text\n[[CC:示例]]内容[[/CC]]\n```',
    '~~~\n[[CC:示例]]内容[[/CC]]\n~~~',
    '    [[CC:示例]]内容[[/CC]]',
])
def test_code_examples_stay_in_body_and_do_not_send(example):
    text = example + '\n[[CC:李四]]请核对[[/CC]]'
    assert split_copies(text) == (example.strip(), [('李四', '请核对')], [])


def test_unclosed_code_fence_is_not_a_copy():
    text = '示例：\n```\n[[CC:李四]]内容[[/CC]]'
    assert split_copies(text) == (text, [], [])


def test_broken_copy_preserves_answer_attachment_and_prior_complete_copy():
    text = '已完成 [图纸](output.dxf)\n[[CC:李四]]已完成[[/CC]]\n[[CC:张三]]未闭合的抄送'
    body, copies, errors = split_copies(text)
    assert body == '已完成 [图纸](output.dxf)'
    assert copies == [('李四', '已完成')]
    assert errors
    assert '未闭合的抄送' not in body


def test_orphan_end_marker_keeps_surrounding_answer():
    body, copies, errors = split_copies('已完成[[/CC]]，附件：[图纸](output.dxf)')
    assert body == '已完成，附件：[图纸](output.dxf)'
    assert not copies and errors


def test_nested_copies_are_not_sent_but_outer_answer_survives():
    body, copies, errors = split_copies('原答复[[CC:甲]]甲正文[[CC:乙]]乙正文[[/CC]]甲结尾[[/CC]]后续答复')
    assert body == '原答复后续答复'
    assert not copies and errors


def test_copy_content_can_include_a_code_example():
    assert split_copies('[[CC:李四]]请检查 `[[CC:示例]]文字[[/CC]]` 的格式[[/CC]]') == (
        '', [('李四', '请检查 `[[CC:示例]]文字[[/CC]]` 的格式')], [])
