`python -m recovery` writes its output as UTF-8 whatever its stdout is. Piped on Windows, `recovery watch --follow` ended with UnicodeEncodeError on an arrow in a repair session's own words (I-254).
