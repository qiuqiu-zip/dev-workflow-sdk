from scripts.desktop_a06r4_panel_probe import classify_sample


def test_classifies_browser_slow_panel_as_product_ui_scheduling():
    sample = {
        "browser_click_to_panel_shell_ms": 140.0,
        "browser_click_to_meaningful_content_ms": 575.682,
        "probe_overhead_ms": 0.0,
        "unparsed_timeline": False,
        "api_resources": [],
    }
    assert classify_sample(sample) == "PRODUCT_UI_SCHEDULING"


def test_classifies_external_only_slow_sample_as_probe_contamination():
    sample = {
        "browser_click_to_panel_shell_ms": 8.0,
        "browser_click_to_meaningful_content_ms": 16.0,
        "probe_overhead_ms": 575.0,
        "unparsed_timeline": False,
        "api_resources": [],
    }
    assert classify_sample(sample) == "PLAYWRIGHT_CDP_PROBE_CONTAMINATION"


def test_unparsed_sample_is_not_passable():
    assert classify_sample({"unparsed_timeline": True}) == "UNCLASSIFIED"
