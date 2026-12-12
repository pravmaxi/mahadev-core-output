import base64, io, zipfile, pathlib, datetime
ROOT = pathlib.Path('/home/user/mahadev-core-output/Arena')
OUT = pathlib.Path('/home/user/mahadev-core-output/Mahadev_Continuation_COMPLETE.command')
FILES = ['app.py','backtest.py','data.py','live_engine.py','paper_engine.py','paper_profiles.py',
 'research_autotest.py','research_batch.py','settings.py','sheets.py','research_backtest.py',
 'research_continuation.py','research_data.py','research_routes.py','requirements.txt','README.md',
 'CONTINUATION_LOGIC.md','templates/base.html','templates/live_trading.html','templates/paper_trading.html',
 'templates/research_backtest.html','templates/research_base.html','templates/research_scanner.html',
 'test_arena.py','test_paper_preview.py','test_paper_profiles.py','test_paper_sessions.py',
 'test_continuation_json_paper.py','test_continuation_json_paper_FULL.py','test_continuation_ltp.py',
 'test_continuation_ltp_FULL.py','test_research_continuation.py','test_full_aliases.py',
 'test_continuation_history_view.py','test_continuation_history_view_FULL.py',
 'indicators/__init__.py',
 'indicators/chandelier.py','indicators/common.py','indicators/support_resistance.py','indicators/t3.py',
 'indicators/wavetrend.py']
buf = io.BytesIO(); stamp = datetime.datetime(2026, 12, 2, 0, 0, 0)
with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for name in FILES:
        info = zipfile.ZipInfo(name, date_time=stamp.timetuple()[:6])
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        z.writestr(info, (ROOT / name).read_bytes())
payload = base64.b64encode(buf.getvalue()).decode()
lines = [payload[i:i + 76] for i in range(0, len(payload), 76)]
script = OUT.read_text()
head = script.split("<<'MAHADEV_PAYLOAD'\n", 1)[0]
tail = script.split("\nMAHADEV_PAYLOAD\n", 1)[1]
OUT.write_text(head + "<<'MAHADEV_PAYLOAD'\n" + "\n".join(lines) + "\nMAHADEV_PAYLOAD\n" + tail)
print('files:', len(FILES), 'bytes:', OUT.stat().st_size)
