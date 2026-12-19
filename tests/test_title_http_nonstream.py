from types import SimpleNamespace

from titles.title_process import title_process


def test_title_polishing_uses_non_stream_http_branch(tmp_path):
    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=SimpleNamespace(
                        content='[{"id": "T0001", "level": 1, "type": "title"}]'
                    )
                )]
            )

    fake_client = SimpleNamespace(
        _http_transport=True,
        _stream_enabled=False,
        chat=SimpleNamespace(completions=FakeCompletions()),
    )
    json_data = {
        'output': [
            {
                'page_idx': 0,
                'index': 0,
                'type': 'title',
                'lines': [{'spans': [{'type': 'text', 'content': '一、引言'}]}],
            }
        ]
    }

    _, error = title_process(
        fake_client,
        'fake-model',
        json_data,
        str(tmp_path),
        'doc',
        'folder',
        False,
    )

    assert error == ''
    assert len(calls) == 1
    assert calls[0]['stream'] is False
    assert 'extra_body' not in calls[0]


def test_title_polishing_streams_when_enabled(tmp_path):
    calls = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)

            def chunks():
                yield SimpleNamespace(choices=[SimpleNamespace(
                    delta=SimpleNamespace(content='[{"id": "T0001",')
                )])
                yield SimpleNamespace(choices=[SimpleNamespace(
                    delta=SimpleNamespace(content=' "level": 1, "type": "title"}]')
                )])

            return chunks()

    fake_client = SimpleNamespace(
        _http_transport=True,
        _stream_enabled=True,
        chat=SimpleNamespace(completions=FakeCompletions()),
    )
    json_data = {
        'output': [
            {
                'page_idx': 0,
                'index': 0,
                'type': 'title',
                'lines': [{'spans': [{'type': 'text', 'content': '一、引言'}]}],
            }
        ]
    }

    _, error = title_process(
        fake_client,
        'fake-model',
        json_data,
        str(tmp_path),
        'doc',
        'folder',
        False,
    )

    assert error == ''
    assert len(calls) == 1
    assert calls[0]['stream'] is True
