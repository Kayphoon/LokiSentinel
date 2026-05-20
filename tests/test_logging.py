import logging

from loki_sentinel.logging import RedactingFormatter, setup_logging


def test_logging_redacts_all_known_secret_shapes(tmp_path) -> None:
    log_path = setup_logging(log_dir=tmp_path)
    logger = logging.getLogger("loki_sentinel")

    try:
        raise RuntimeError("FEISHU_APP_SECRET=boom")
    except RuntimeError:
        logger.exception("GRAFANA_API_KEY=graf Authorization: Bearer token OPENAI_API_KEY=model")

    content = log_path.read_text(encoding="utf-8")
    assert "boom" not in content
    assert "graf" not in content
    assert "token" not in content
    assert "model" not in content
    assert "***REDACTED***" in content


def test_formatter_redacts_normal_messages() -> None:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "Bearer abc", (), None)

    assert "abc" not in RedactingFormatter("%(message)s").format(record)
