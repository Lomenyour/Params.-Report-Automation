"""Qt/HTML economy table, local threshold editor and accepted loss rows."""
from dataclasses import replace
from pathlib import Path
import json
import sys
import time
from unittest.mock import Mock

import pandas as pd

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'scr'),str(ROOT/'tests')]
from PySide6.QtWidgets import QApplication
from desktop_app import DesktopWindow
from economics import LocalEconomicsThresholds, POWER_HOURS
from test_period_economics import fixture,calculate
from test_vna_regression_modes import fixture as snapshot_fixture

app=QApplication([])
window=DesktopWindow();window.show()
errors=[]
window.page.javaScriptConsoleMessage=lambda level,message,line,source:errors.append(message)


def pump(seconds=.05):
    until=time.monotonic()+seconds
    while time.monotonic()<until:app.processEvents();time.sleep(.005)


def js(code):
    result=[];window.page.runJavaScript(code,lambda value:result.append(value))
    until=time.monotonic()+8
    while not result and time.monotonic()<until:pump()
    assert result,code
    return result[0]


def wait(code):
    until=time.monotonic()+20
    while time.monotonic()<until:
        if js(code):return
        pump()
    raise AssertionError(code)


try:
    until=time.monotonic()+25
    while not window.controller.ready and time.monotonic()<until:pump()
    assert window.controller.ready,errors
    data=fixture();data['fuel_specific']=float('nan')
    result=calculate(data)
    c=window.controller;c._show_table('economics',result['table']);c.chart_tabs.select('economics')
    wait("document.querySelector('.gtu-data-table')!==null")
    assert js("document.querySelector('.gtu-data-table').textContent.includes('Порог Nприв, МВт')")
    assert js("document.querySelector('.gtu-data-table').textContent.includes('Учтено для перерасхода, ч')")
    assert js("document.querySelector('.gtu-data-table').textContent.includes('газ: нет данных')")
    assert not js("document.querySelector('.gtu-data-table').textContent.includes('NaN')")
    assert not js("document.querySelector('.gtu-data-table').textContent.includes('nan')")
    for width,height in ((900,600),(1200,800)):
        window.resize(width,height);pump(.3)
        assert js('document.documentElement.scrollWidth===innerWidth')
        assert js("document.querySelector('.gtu-view-viewport').scrollWidth>document.querySelector('.gtu-view-viewport').clientWidth")
        js("document.querySelector('.gtu-view-viewport').scrollLeft=10000")
        pump(.1)
        window.view.grab().save(str(ROOT/f'build_test/period_economics_qa_20261112/economics-{width}.png'))

    station = c.station_repository.get_station('syz_tec')
    c.station_var.set(station.name)
    original = replace(snapshot_fixture(), tariffs_station_id=station.id)
    c.last_result = original
    c._update_input_controls()
    c._show_table('economics', dict(original.sections)['Экономика'])
    open_button = 'document.querySelector(\'[data-action="editEconomicsThresholds"]\')'
    wait(f'{open_button} && !{open_button}.disabled')
    assert js(f'{open_button}.nextElementSibling.dataset.action==="editTariffs"')

    js(f'{open_button}.click()')
    wait("document.querySelector('.gtu-dialog')?.dataset.kind==='economicsThresholds'")
    assert js("document.querySelectorAll('.gtu-economics-threshold-period').length===2")
    assert js("document.querySelector('.gtu-economics-threshold-period').textContent.includes('Авто · 110')")
    assert js("document.querySelector('.gtu-economics-threshold-period').textContent.includes('Авто · 63')")
    assert js("[...document.querySelectorAll('.gtu-dialog input')].every(input=>input.value==='')")

    c.messages.showerror = Mock()
    js("document.querySelector('[data-threshold=vna]').value='105,1';document.querySelector('.gtu-dialog .gtu-primary').click()")
    pump(.15)
    assert c.messages.showerror.called
    assert '105 %' in c.messages.showerror.call_args.args[1]
    assert c.last_result is original and c.dialog is not None

    js("""document.querySelector('[data-threshold=power]').value='119';
    document.querySelector('[data-threshold=vna]').value='63,25';
    document.querySelector('.gtu-dialog input').dispatchEvent(
      new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}));""")
    wait("!document.querySelector('.gtu-dialog') && document.querySelector('.gtu-data-table').textContent.includes('63.250')")
    applied = c.last_result
    assert applied.local_economics_thresholds == {1: LocalEconomicsThresholds(119., 63.25)}
    assert dict(applied.sections)['Экономика'].iloc[0][POWER_HOURS] == .5
    assert applied.pressure_chart is original.pressure_chart
    assert applied.station_tariffs == original.station_tariffs

    js(f'{open_button}.click()')
    wait("document.querySelector('.gtu-dialog')?.dataset.kind==='economicsThresholds'")
    assert js("document.querySelector('[data-threshold=vna]').value==='63,25'")
    window.resize(900,600)
    pump(.2)
    assert js("""(()=>{const dialog=document.querySelector('.gtu-dialog').getBoundingClientRect();
      return dialog.left>=0 && dialog.top>=0 && dialog.right<=innerWidth && dialog.bottom<=innerHeight;})()""")
    screenshot = ROOT/'build_test/vna_economics_thresholds_20261209'
    screenshot.mkdir(parents=True, exist_ok=True)
    window.view.grab().save(str(screenshot/'economics_thresholds_900.png'))
    js("document.querySelectorAll('[data-threshold=vna]')[1].value='105';document.querySelector('.gtu-dialog .gtu-primary').click()")
    wait("!document.querySelector('.gtu-dialog') && document.querySelector('.gtu-data-table').textContent.includes('105.000')")
    assert c.last_result.local_economics_thresholds[3] == LocalEconomicsThresholds(vna=105.)
    assert dict(c.last_result.sections)['Экономика'].iloc[1][POWER_HOURS] == 0.

    js(f'{open_button}.click()')
    wait("document.querySelector('.gtu-dialog')?.dataset.kind==='economicsThresholds'")
    js("[...document.querySelectorAll('.gtu-dialog input')].forEach(input=>input.value='');document.querySelector('.gtu-dialog .gtu-primary').click()")
    wait("!document.querySelector('.gtu-dialog') && !document.querySelector('.gtu-data-table').textContent.includes('63.250')")
    assert not c.last_result.local_economics_thresholds
    pd.testing.assert_frame_equal(dict(c.last_result.sections)['Экономика'],dict(original.sections)['Экономика'])
    assert not errors,errors
    print('PASS: economy table, local threshold editor, automatic hints, validation, manual recalculation, 105% and automatic reset')
finally:
    window.close();app.processEvents()
