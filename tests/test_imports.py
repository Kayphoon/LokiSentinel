def test_package_importable() -> None:
    import loki_sentinel

    assert loki_sentinel.__name__ == "loki_sentinel"
