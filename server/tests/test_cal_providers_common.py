import pytest

from todo_server.cal.providers.common import find_meeting_url as fm, html_to_plain_text as h


@pytest.mark.parametrize("raw,want", [
    (None, ""), ("", ""),
    ("  arrive <5 min late>  ", "arrive <5 min late>"),
    ("Tom &amp; Jerry", "Tom & Jerry"),
    ("&lt;not html&gt;", "<not html>"),
    ("&#65;&#x42;&#67;", "ABC"),
    ("a&nbsp;b", "a b"),
    ("<p>Line one</p><p>Line two</p>", "Line one\n\nLine two"),
    ("<p>Solo line</p>", "Solo line"),
    ("First<br>Second<br/>Third", "First\nSecond\nThird"),
    ("<ul><li>Alpha</li><li>Beta</li></ul>", "• Alpha\n• Beta"),
    ('Call <b>Jane</b> or see <a href="https://example.com">the doc</a>.', "Call Jane or see the doc."),
    ("<div>Keep</div><script>evil()</script><style>.x{}</style>", "Keep"),
    ("&lt;p&gt;Hi &amp; bye&lt;/p&gt;", "Hi & bye"),
    ("<p>Use the tag &lt;br&gt; for line breaks.</p>", "Use the tag <br> for line breaks."),
    ("<p>Type &lt;li&gt;Item&lt;/li&gt; to add.</p>", "Type <li>Item</li> to add."),
    ("Before\n-----\nAfter\n=====\nEnd\n*****", "Before\nAfter\nEnd"),
    ("Before\n***\nAfter", "Before\n***\nAfter"),
    ("One\n\n\n\n\nTwo", "One\n\nTwo"),
    ("<p>One   </p><p>Two\t</p>", "One\n\nTwo"),
    ("<p></p><p>  Hello  </p><p></p>", "Hello"),
    ("<b>x</b><!-- c -->y", "xy"),
])
def test_html_to_plain_text(raw, want):
    assert h(raw) == want


def test_unclosed_style_does_not_hide_later_script():
    assert "alert(1)" not in h("<b>x</b><style>broken <script>alert(1)</script>")


def test_truncates_with_ellipsis():
    out = h("x" * 4010, max_len=4000)
    assert len(out) == 4000 and out.endswith("…")


@pytest.mark.parametrize("loc,desc,want", [
    ("", "Join: https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc/0?context=%7b%7d",
     "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc/0?context=%7b%7d"),
    ("", "https://us02web.zoom.us/j/1234567890?pwd=abc", "https://us02web.zoom.us/j/1234567890?pwd=abc"),
    ("", "https://zoom.us/my/jane.doe", "https://zoom.us/my/jane.doe"),
    ("", "Join at https://meet.google.com/abc-defg-hij", "https://meet.google.com/abc-defg-hij"),
    ("", "https://company.webex.com/meet/jane", "https://company.webex.com/meet/jane"),
    ("", "https://whereby.com/my-room", "https://whereby.com/my-room"),
    ("", "https://meet.jit.si/Room", "https://meet.jit.si/Room"),
    ("https://meet.google.com/loc-atio-nxx", "https://meet.google.com/desc-ript-ion",
     "https://meet.google.com/loc-atio-nxx"),
    ("", "See https://example.com/agenda.pdf", None),
    ("", "http://meet.jit.si/insecure", None),
    (None, None, None),
    ("", "https://us02web.zoom.us/j/123?pwd=a&amp;b=2", "https://us02web.zoom.us/j/123?pwd=a&b=2"),
    ("", "Join here (https://meet.google.com/abc-defg-hij).", "https://meet.google.com/abc-defg-hij"),
    ("", '<a href="https://teams.live.com/meet/12345?p=x">Join</a>', "https://teams.live.com/meet/12345?p=x"),
    ("", "https://teams.microsoft.com/meet/123456789?p=abcXYZ", "https://teams.microsoft.com/meet/123456789?p=abcXYZ"),
    ("", "https://help.webex.com/en-us/article/123", None),
    ("", "https://www.webex.com", None),
    ("", "https://company.webex.com/team/announcements", None),
    ("", "https://company.webex.com/webappng/sites/company/j.php?MTID=abc123",
     "https://company.webex.com/webappng/sites/company/j.php?MTID=abc123"),
    ("", "https://whereby.com", None),
    ("", "https://teams.microsoft.com/l/meetup-join/abc&nbsp;<br>", "https://teams.microsoft.com/l/meetup-join/abc"),
    ("", "https://acme.zoom.us/j/1&#32;--foo", "https://acme.zoom.us/j/1"),
    ("", "https://meet.jit.si/room&#10;xyz", "https://meet.jit.si/room"),
    ("", "https://teams.live.com/meetingOptions/abc", None),
    ("", "https://meet.jit.si", None),
])
def test_find_meeting_url(loc, desc, want):
    assert fm(loc, desc) == want
