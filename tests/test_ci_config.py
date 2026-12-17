from tests.conftest import weasyprint_skip_allowed


def test_weasyprint_skip_allowed_locally():
    assert weasyprint_skip_allowed({}) is True
    assert weasyprint_skip_allowed({"CI": ""}) is True


def test_weasyprint_skip_forbidden_in_ci(monkeypatch):
    assert weasyprint_skip_allowed({"CI": "true"}) is False
    monkeypatch.setenv("CI", "true")
    assert weasyprint_skip_allowed() is False
    monkeypatch.delenv("CI")
    assert weasyprint_skip_allowed() is True
