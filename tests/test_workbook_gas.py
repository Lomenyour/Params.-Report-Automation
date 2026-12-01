"""Gas input provenance and optional corrections in the ordinary workbook adapter."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from openpyxl import Workbook, load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scr'))

from gas_passport import read_book_passport
from result_export import DataSheetValues, save_result_workbook
from VNA_full import add_gtu_efficiency
from workbook_gas import (DENSITY, HEAT, RATIO, WorkbookGasSettings, load_workbook_gas_settings,
                          read_workbook_gas, save_workbook_gas_settings)
from test_workbook_profiles import fixture
import workbook_profile as wp


class WorkbookGasTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.path=self.root/'source.xlsx'
        self.dates=pd.date_range('2026-01-01',periods=5,freq='30min')
        book=Workbook()
        book.active.title='Данные'
        book.active.append(['Дата','N, МВт'])
        for date in self.dates[:4]:
            book.active.append([date.to_pydatetime(),100])
        data=book.create_sheet('Результаты')
        data.append([None,'кг/м3','МДж/м3',.9594])
        data.append(['Дата',.73,35.6751,'Methane'])
        for day, density, heat in zip(self.dates,[.6929,None,.7012,None],[34.07,None,34.43,None]):
            if day < self.dates[-1]:
                data.append([day.to_pydatetime(),density,heat])
        book.save(self.path)

    def test_dated_history_preserves_changes_and_only_extends_after_input(self):
        gas=read_workbook_gas(self.path)
        self.assertEqual(gas.source,'Результаты')
        self.assertEqual(gas.continuation,(.7012,34.43))
        values=gas.values(self.dates)
        np.testing.assert_allclose(values[DENSITY],[.6929,np.nan,.7012,np.nan,.7012])
        np.testing.assert_allclose(values[HEAT],[34.07,np.nan,34.43,np.nan,34.43])
        np.testing.assert_allclose(values[RATIO],12.011/(4*1.008))
        self.assertIn('приближение по метану',gas.summary())

    def test_manual_pair_and_ratio_are_kept_for_that_workbook_and_unit(self):
        settings=WorkbookGasSettings.from_fields({'density':'0,71','heat':'35','ratio':'3.05'})
        with patch.dict(os.environ,LOCALAPPDATA=str(self.root)):
            save_workbook_gas_settings(self.path,'foo','1',settings)
            self.assertIsNone(load_workbook_gas_settings(self.path,'foo','2'))
            self.assertIsNone(load_workbook_gas_settings(self.root/'other.xlsx','foo','1'))
            restored=load_workbook_gas_settings(self.path,'foo','1')
        self.assertEqual(restored,settings)
        gas=read_workbook_gas(self.path,restored)
        values=gas.values(self.dates)
        self.assertEqual(values[HEAT][-1],35.)
        self.assertEqual(values[HEAT][0],34.07)
        np.testing.assert_allclose(values[RATIO],3.05)
        for values in ({'density':.7},{'methane_percent':150},{'heat':'NaN'},{'ratio':-1}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                WorkbookGasSettings.from_fields(values)

    def test_export_reuses_values_and_identifies_inferred_ratio(self):
        gas=read_workbook_gas(self.path)
        body=DataSheetValues(pd.DataFrame([['Дата'],*[[date] for date in self.dates]]),0)
        output=self.root/'result.xlsx'
        save_result_workbook(body,[],output,gas_passport=gas,book_profile={'columns':[{'role':'date','column':'A'}]})
        self.assertIsNone(read_book_passport(output,'foo','1'))
        restored=read_workbook_gas(output)
        self.assertEqual(restored.source,'Газ из книги')
        np.testing.assert_allclose(restored.values(self.dates)[HEAT],gas.values(self.dates)[HEAT])
        self.assertEqual(restored.ch_fallback()[1],'приближение по метану')

    def test_missing_heat_is_not_a_zero_efficiency_in_fallback_mode(self):
        data=pd.DataFrame({'power':[100.],'fuel':[32000.],'gas_temperature':[20.],
                           'gas_pressure':[2.],'q_lower':[np.nan]})
        self.assertEqual(add_gtu_efficiency(data)['eta_gtu'].iloc[0],0.)
        data.attrs['workbook_gas']=True
        self.assertTrue(pd.isna(add_gtu_efficiency(data)['eta_gtu'].iloc[0]))

    def test_incomplete_legacy_passport_can_supply_a_single_named_pair(self):
        book=load_workbook(self.path)
        del book['Результаты']
        sheet=book.create_sheet('Результаты')
        sheet.append(['ρ, кг/м³','Qнр, МДж/м³','C/H',.9594])
        sheet.append([.71,35.,None,'Methane'])
        book.save(self.path)
        self.assertIsNone(read_book_passport(self.path,'foo','1'))
        gas=read_workbook_gas(self.path)
        self.assertEqual(gas.continuation,(.71,35.))
        np.testing.assert_allclose(gas.values(self.dates)[RATIO],12.011/(4*1.008))

    def test_missing_input_stays_unavailable_through_excel_iferror(self):
        path=self.root/'missing.xlsx'
        fixture(path)
        book=load_workbook(path);sheet=book['Данные']
        sheet['Q1']='ρ, кг/нм³'
        for row in (2,3,4):
            sheet[f'Q{row}']='=1/0'  # Overridden by the workbook-gas input in this mode.
            sheet[f'K{row}']=f'=IFERROR(J{row}/Q{row},0)'
            sheet[f'M{row}']='=84'
        book.save(path)
        layout=wp.read_layout(path)
        with patch.object(wp,'profile_path',return_value=self.root/'profiles.json'):
            setup=wp.confirm(layout,'foo','1',wp.suggestions(layout,'foo','1'),save=False)
        wp.validate_recalculation(setup,workbook_gas=True)
        frame=layout.values.copy()
        diagnostics=setup.recalculate(frame,passport=read_workbook_gas(path,setup=setup))
        self.assertTrue(frame.I.notna().all())
        self.assertTrue(frame.K.isna().all() and frame.L.isna().all())
        self.assertEqual(diagnostics['Нет газовых данных для K'],3)


class EmptyCorrectionTests(unittest.TestCase):
    def fixture(self, correction=None, expression='H{row}/N{row}'):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path=Path(folder.name)/'corrections.xlsx'
        fixture(path)
        book=load_workbook(path)
        sheet=book['Данные'];sheet['N1']='kPη'
        for row in (2,3,4):
            sheet[f'N{row}']=correction if row==2 else None
            sheet[f'M{row}']='=84'
            sheet[f'I{row}']='='+expression.format(row=row)
        book.save(path)
        layout=wp.read_layout(path)
        with patch.object(wp,'profile_path',return_value=Path(folder.name)/'profiles.json'):
            setup=wp.confirm(layout,'foo','1',wp.suggestions(layout,'foo','1'),save=False)
        return setup,layout.values.copy()

    def test_blank_factor_is_neutral_only_in_calculation(self):
        for formula in ('H{row}/N{row}', 'H{row}*N{row}', 'H{row}+N{row}', "H{row}/'Данные'!$N$2"):
            with self.subTest(formula=formula):
                setup,frame=self.fixture(expression=formula)
                wp.validate_recalculation(setup)
                self.assertEqual(setup.empty_corrections,{'N':'kPη'})
                setup.recalculate(frame)
                np.testing.assert_allclose(frame.I,[102,103,104])
                self.assertTrue(frame.N.isna().all())

    def test_partial_nonempty_literal_errors_and_uncached_formulas_are_not_omitted(self):
        for explicit in (1., '#DIV/0!', '=1/0'):
            with self.subTest(explicit=explicit):
                setup,_=self.fixture(explicit)
                self.assertFalse(setup.empty_corrections)

    def test_unrecognized_operation_has_actionable_error(self):
        setup,_=self.fixture(expression='H{row}^N{row}')
        with self.assertRaisesRegex(ValueError,'пустая поправка'):
            wp.validate_recalculation(setup)


if __name__=='__main__':
    unittest.main()
