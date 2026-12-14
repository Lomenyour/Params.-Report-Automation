"""Workbook bindings, formula dependencies, current coefficients and portable exports."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from openpyxl import Workbook, load_workbook

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scr'))
import workbook_profile as wp
from workbook_formulas import FormulaParser, FormulaEvaluator
from data_assembly import SensorMapping, assemble_sensor_data
from result_export import save_result_workbook


def fixture(path, coefficient=.8, extra=False):
    book=Workbook(); sheet=book.active; sheet.title='Данные'
    sheet.append(['Тнк, °С','ВНА','Дата','Pатм, кПа','Pнк, мбар','Ркк, бар',
                  'Ткк, °С','N, МВт','Nприв, МВт','B, нм3/ч','Bприв, нм3/ч',
                  'bприв','ηoi_Cprop','Поправка','Недовыработка','Средняя потеря'])
    for row in (2,3,4):
        sheet.append([20,90,pd.Timestamp('2026-01-01')+pd.Timedelta(minutes=(row-2)*30),
                      101,1000,10,300,100+row,f'=H{row}/N{row}',20000,
                      f'=J{row}*I{row}/H{row}',f'=K{row}/I{row}',84,
                      "='Поправки'!$A$1",'=9/0',f'=O{row}'])
    constants=book.create_sheet('Поправки');constants['A1']=coefficient
    if extra:sheet['A1']='Температура входа'
    book.save(path)


class FormulaTests(unittest.TestCase):
    def run_formula(self,formula,frame=None,constants=None,recipes=None):
        node=FormulaParser(formula,2).parse()
        frame=pd.DataFrame({'A':[2.,3.,4.],'B':[5.,6.,7.]}) if frame is None else frame
        return FormulaEvaluator(frame,recipes or {},constants or {}).evaluate(node)

    def test_arithmetic_conditions_and_blanks_in_ranges(self):
        np.testing.assert_allclose(self.run_formula('IF(A2>2,(A2+B2)^2,0)'),[0,81,121])
        np.testing.assert_allclose(self.run_formula('SUM(A2:B2)'),[7,9,11])
        np.testing.assert_allclose(self.run_formula('AVERAGE(A2:A3)'),[2.5,3.5,4.])
        np.testing.assert_allclose(self.run_formula('IFERROR(A2/0,1)'),[1,1,1])

    def test_relative_rows_and_cross_sheet_absolute_constants(self):
        np.testing.assert_allclose(self.run_formula("A2*'Своя поправка'!$C$8",constants={'Своя поправка!C8':.5}),[1,1.5,2])
        result=self.run_formula('A3-A2');np.testing.assert_allclose(result[:2],[1,1]);self.assertTrue(np.isnan(result[-1]))

    def test_unsupported_external_and_code_like_expressions_rejected(self):
        for text in ('SHELL("anything")','__import__("os")',"'[other.xlsx]Sheet1'!A2",'UNSUPPORTED(A2)'):
            with self.subTest(text=text),self.assertRaises(ValueError):FormulaParser(text,2).parse()

    def test_cycles_raise_before_writing_calculated_values(self):
        recipes={col:{'node':FormulaParser(formula,2).parse()} for col,formula in {'A':'B2+1','B':'A2+1'}.items()}
        with self.assertRaisesRegex(ValueError,'Циклическая'):FormulaEvaluator(pd.DataFrame({'A':[1],'B':[2]}),recipes,{}).column('A')

    def test_aggregate_does_not_hide_calculated_error_and_round_matches_excel(self):
        recipes={'A':{'node':FormulaParser('1/0',2).parse()}}
        self.assertTrue(np.isnan(self.run_formula('SUM(A2:B2)',recipes=recipes)).all())
        np.testing.assert_allclose(self.run_formula('ROUND(A2,0)',frame=pd.DataFrame({'A':[.5,-.5,2.5]})),[1,-1,3])

    def test_intermediate_arithmetic_error_is_not_a_finite_result(self):
        for expression in ('1/(A2/0)','(A2/0)^0','0*(A2/0)'):
            with self.subTest(expression=expression):
                self.assertTrue(np.isnan(self.run_formula(expression)).all())
        np.testing.assert_allclose(self.run_formula('IFERROR(1/(A2/0),7)'),[7.,7.,7.])

    def test_intermediate_math_function_error_is_not_zero(self):
        frame=pd.DataFrame({'A':[1000.,0.,1.]})
        np.testing.assert_allclose(self.run_formula('1/EXP(A2)',frame=frame),
                                   [np.nan,1.,np.exp(-1.)],equal_nan=True)
        self.assertTrue(np.isnan(self.run_formula('1/POWER(10,1000)')).all())
        self.assertTrue(np.isnan(self.run_formula('1/LN(0)')).all())

    def test_fuel_ratio_propagates_zero_divisor_and_keeps_unchanged_history(self):
        frame=pd.DataFrame({'A':[100.,100.,0.],'B':[20000.,0.,0.],
                            'C':[110.,110.,0.],'D':[1.,1.,1.],'E':[99.,99.,123.]})
        formula='C2/((A2/B2)/D2)'
        evaluator=FormulaEvaluator(frame,{'E':{'node':FormulaParser(formula,2).parse()}},{},
                                   active_mask=[True,True,False])
        np.testing.assert_allclose(evaluator.column('E'),[22000.,np.nan,123.],equal_nan=True)
        evaluator=FormulaEvaluator(frame,{}, {})
        np.testing.assert_allclose(evaluator.evaluate(FormulaParser(f'IFERROR({formula},0)',2).parse()),
                                   [22000.,0.,0.])
        self.assertEqual(evaluator.errors['IFERROR: использована подстановка из формулы'],2)

    def test_broken_references_are_explicit_parse_errors(self):
        for text in ('#REF!','A2+Поправки!#REF!'):
            with self.subTest(text=text),self.assertRaisesRegex(ValueError,'Повреждённая ссылка #REF!'):
                FormulaParser(text,2).parse()


class WorkbookProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name); self.path=self.root/'book.xlsx';fixture(self.path)
        self.store=self.root/'profiles.json'
        self.patch=patch.object(wp,'profile_path',return_value=self.store);self.patch.start();self.addCleanup(self.patch.stop)
        self.layout=wp.read_layout(self.path)

    def setup_book(self,save=False):
        rows=wp.suggestions(self.layout,'station','1')
        # Cached/manual compressor efficiency is intentionally not a formula in this fixture.
        return wp.confirm(self.layout,'station','1',rows,save=save)

    def test_bindings_use_headers_not_excel_positions(self):
        setup=self.setup_book()
        self.assertEqual(setup.bindings['date']['column'],'C')
        self.assertEqual(setup.bindings['t']['column'],'A')
        data=self.layout.values.copy();setup.recalculate(data)
        canonical=setup.canonical(data)
        np.testing.assert_allclose(canonical.power,[102/.8,103/.8,104/.8])
        np.testing.assert_allclose(canonical.p_atm_pa,101000)
        np.testing.assert_allclose(canonical.p_nk_pa,100000)
        np.testing.assert_allclose(canonical.p_kk_mpa,1)
        self.assertNotIn('O',setup.recipes);self.assertNotIn('P',setup.recipes)

    def test_unparseable_formula_tie_reports_broken_reference(self):
        book=load_workbook(self.path)
        for row in (2,3,4):book['Данные'][f'I{row}']=f'=Данные!H{row}+Поправки!#REF!'
        book.save(self.path);self.layout=wp.read_layout(self.path)
        setup=self.setup_book()
        with self.assertRaisesRegex(ValueError,'Колонка I: Повреждённая ссылка #REF!'):
            wp.validate_recalculation(setup)
        self.assertFalse(self.store.exists())

    def test_valid_formula_tie_still_requires_clarification(self):
        book=load_workbook(self.path)
        for row in (2,3,4):book['Данные'][f'I{row}']=f'=H{row}/(N{row}+{row})'
        book.save(self.path);self.layout=wp.read_layout(self.path)
        setup=self.setup_book()
        with self.assertRaisesRegex(ValueError,'Колонка I: разные формулы'):
            wp.validate_recalculation(setup)

    def test_confirmation_only_saves_mappings_not_coefficients(self):
        rows=wp.suggestions(self.layout,'station','1')
        self.assertFalse(self.store.exists())
        wp.confirm(self.layout,'station','1',rows,save=True)
        saved=json.loads(self.store.read_text())
        self.assertNotIn('constants',saved['profiles']['station|1']['current'])
        self.assertNotIn('coefficients',saved['profiles']['station|1']['current'])
        self.assertTrue(wp.suggestions(self.layout,'station','1'))

    def test_fso_mapping_survives_import_unit_conversion_and_explicit_helper_choice(self):
        from data_loader import prepare_rh_data
        book=load_workbook(self.path);sheet=book['Данные'];sheet['Q1']='ФСО, кПа'
        for row in (2,3,4):sheet[f'Q{row}']=.1
        book.save(self.path);self.layout=wp.read_layout(self.path)
        setup=self.setup_book(save=True)
        self.assertEqual(setup.sensor_columns['fso'],'Q')
        self.assertEqual(setup.bindings['fso']['unit'],'кПа')
        np.testing.assert_allclose(prepare_rh_data(setup.canonical(self.layout.values)).fso,100.)
        raw=pd.DataFrame({'FILTER':[250.]},index=pd.to_datetime(['2026-01-01 00:30']))
        mapping=SensorMapping('FILTER','Q',.001,parameter='fso',source_unit='Па',target_unit='кПа')
        with patch('data_assembly._read_sensor_sheet',return_value=raw),patch('data_assembly.source_selection_info',return_value={}):
            merged=assemble_sensor_data(self.path,self.path,'Sheet1',[mapping],station_id='syz_tec',
                unit='10',book_setup=setup)
        self.assertEqual(merged.values.loc[pd.Timestamp('2026-01-01 00:30'),'Q'],.25)
        np.testing.assert_allclose(setup.canonical(merged.values).fso,[100.,250.,100.])
        saved=json.loads(self.store.read_text(encoding='utf-8'))
        old=next(row for row in saved['profiles']['station|1']['current']['columns'] if row['column']=='Q')
        old.update(role='',mapping_version=2)
        self.store.write_text(json.dumps(saved),encoding='utf-8')
        rows=wp.suggestions(self.layout,'station','1')
        self.assertEqual(next(row for row in rows if row['column']=='Q')['role'],'fso')
        next(row for row in rows if row['column']=='Q')['role']=''
        wp.confirm(self.layout,'station','1',rows,save=True)
        self.assertEqual(next(row for row in wp.suggestions(self.layout,'station','1') if row['column']=='Q')['role'],'')

    def test_power_factor_correction_upgrades_old_profiles_and_uses_book_constant(self):
        from workbook_mapping_ui import formula_view

        role = 'correction_power_factor_power'
        for header in ('kcosφN', 'kcosϕN', 'kcosфN', 'Кcos(φ)N, о.е.'):
            with self.subTest(header=header):
                self.assertEqual(wp.suggested_role(header, 'station'), role)
        self.assertEqual(wp.suggested_role('cosφ', 'station'), 'power_factor')

        book = load_workbook(self.path)
        sheet = book['Данные']
        sheet['N1'] = 'kcosфN'
        for row_number in (2, 3, 4):
            sheet[f'M{row_number}'] = '=84'
            sheet[f'N{row_number}'] = .9
        book.save(self.path)
        self.layout = wp.read_layout(self.path)
        rows = wp.suggestions(self.layout, 'station', '1')
        correction = next(row for row in rows if row['column'] == 'N')
        self.assertEqual((correction['role'], correction['kind'], correction['unit']),
                         (role, 'computed', 'о.е.'))

        correction.update(role='', kind='measured', unit='')
        wp.confirm(self.layout, 'station', '1', rows)
        saved = json.loads(self.store.read_text(encoding='utf-8'))
        for row in saved['profiles']['station|1']['current']['columns']:
            row['mapping_version'] = 3
        self.store.write_text(json.dumps(saved), encoding='utf-8')

        rows = wp.suggestions(self.layout, 'station', '1')
        correction = next(row for row in rows if row['column'] == 'N')
        self.assertEqual((correction['role'], correction['kind']), (role, 'computed'))
        preview = next(row for row in formula_view(self.layout, rows)['rows'] if row['column'] == 'N')
        self.assertTrue(preview['constant_value'])
        self.assertEqual(preview['display_formula'], 'kcosφN = 0.9')
        setup = wp.confirm(self.layout, 'station', '1', rows, save=False)
        wp.validate_recalculation(setup)
        values = self.layout.values.copy()
        values.loc[1, 'N'] = np.nan
        setup.recalculate(values, changed_dates=[values.loc[1, 'C']])
        self.assertEqual(values.loc[1, 'N'], .9)
        self.assertAlmostEqual(values.loc[1, 'I'], 103 / .9)

        correction['role'] = ''
        wp.confirm(self.layout, 'station', '1', rows)
        restored = next(row for row in wp.suggestions(self.layout, 'station', '1') if row['column'] == 'N')
        self.assertEqual(restored['role'], '')

    def test_ready_book_temperature_and_inch_pressure_use_shared_converter(self):
        from unit_conversions import convert_units
        for unit in ('K','°F'):
            with self.subTest(unit=unit):
                rows=wp.suggestions(self.layout,'station','1')
                next(row for row in rows if row['column']=='A')['unit']=unit
                next(row for row in rows if row['column']=='D')['unit']='дюйм рт. ст. (условн.)'
                setup=wp.confirm(self.layout,'station','1',rows,save=False)
                frame=self.layout.values.copy(deep=True)
                frame['A']=convert_units(pd.to_numeric(frame.A), '°C',unit)
                frame['D']=convert_units(pd.to_numeric(frame.D),'кПа','inHg')
                before=frame.copy(deep=True)
                canonical=setup.canonical(frame)
                np.testing.assert_allclose(canonical.t,20.,atol=1e-12)
                np.testing.assert_allclose(canonical.p_atm_pa,101000.)
                pd.testing.assert_frame_equal(frame,before)

    def test_degree_vna_import_preserves_raw_angles_and_book_formula_inputs(self):
        book=load_workbook(self.path)
        sheet=book['Данные']
        sheet['B1']='ВНА,⁰'
        for row, angle in enumerate((-15, 60, 110), start=2):
            sheet[f'B{row}']=angle
            sheet[f'N{row}']=f'=B{row}/100'
        book.save(self.path)
        self.layout=wp.read_layout(self.path)
        rows=wp.suggestions(self.layout,'station','1')
        vna=next(row for row in rows if row['role']=='vna')
        self.assertEqual(vna['unit'],'°')
        setup=wp.confirm(self.layout,'station','1',rows,save=True)
        self.assertEqual(setup.sensor_columns['vna'],'B')
        self.assertNotIn('vna_angle_scale',setup.bindings['vna'])

        date=pd.Timestamp('2026-01-01 00:30')
        raw=pd.DataFrame({'IGV':[70.]},index=[date])
        mapping=SensorMapping('IGV','B',source_unit='deg',target_unit='°')
        with patch('data_assembly._read_sensor_sheet',return_value=raw),patch('data_assembly.source_selection_info',return_value={}):
            merged=assemble_sensor_data(self.path,self.path,'Sheet1',[mapping],
                station_id='syz_tec',unit='10',book_setup=setup)
        self.assertEqual(merged.headers['B'],'ВНА, °')
        self.assertEqual(merged.values.loc[date,'B'],70.)
        setup.recalculate(merged.values)
        self.assertAlmostEqual(merged.values.loc[date,'N'],.70)
        canonical=setup.canonical(merged.values)
        self.assertEqual(canonical.attrs['vna_unit'],'°')
        np.testing.assert_allclose(canonical.vna,[-15.,70.,110.])
        np.testing.assert_allclose(merged.values['B'].astype(float),[-15.,70.,110.])

    def test_degree_vna_audits_nonfinite_values_without_clipping_the_angles(self):
        rows=wp.suggestions(self.layout,'station','1')
        vna=next(row for row in rows if row['role']=='vna')
        vna.update(unit='deg')
        setup=wp.confirm(self.layout,'station','1',rows,save=False)
        angles=[-15,0,83,100,104,np.inf,None,'ошибка']
        frame=self.layout.values.iloc[np.zeros(len(angles),dtype=int)].reset_index(drop=True)
        frame['B']=angles
        frame['C']=pd.date_range('2026-01-01',periods=len(frame),freq='30min')
        before=frame.copy(deep=True)
        canonical=setup.canonical(frame)
        np.testing.assert_allclose(canonical.vna,[-15,0,83,100,104,np.inf,np.nan,np.nan],equal_nan=True)
        audit=setup.audit(canonical)
        self.assertEqual(audit['единица ВНА'],'°')
        self.assertEqual(audit['недоступные углы ВНА'],3)
        pd.testing.assert_frame_equal(frame,before)

    def test_old_vna_calibration_is_ignored_and_portable_profiles_keep_degrees(self):
        from data_assembly import AssembledData

        self.layout.headers['B']='ВНА, градус'
        rows=wp.suggestions(self.layout,'station','1')
        wp.confirm(self.layout,'station','1',rows)
        saved=json.loads(self.store.read_text(encoding='utf-8'))
        old=next(row for row in saved['profiles']['station|1']['current']['columns'] if row['role']=='vna')
        old['vna_angle_scale']=[30.5,80.5]
        self.store.write_text(json.dumps(saved),encoding='utf-8')
        setup=self.setup_book(save=True)
        self.assertEqual(setup.bindings['vna']['unit'],'°')
        self.assertNotIn('vna_angle_scale',setup.bindings['vna'])
        values=self.layout.values.copy()
        values['B']=[-15,55.5,104]
        data=AssembledData(values,setup.import_headers(self.layout.headers),0,0,{},[])
        path=self.root/'portable-angle.xlsx'
        save_result_workbook(data,[],path,book_profile=setup.metadata())
        portable=wp.read_layout(path)
        with patch.object(wp,'profile_path',return_value=self.root/'absent.json'):
            restored=wp.confirm(portable,'station','1',wp.suggestions(portable,'station','1'),save=False)
        self.assertEqual(restored.bindings['vna']['unit'],'°')
        self.assertNotIn('vna_angle_scale',restored.bindings['vna'])
        np.testing.assert_allclose(restored.canonical(portable.values).vna,[-15,55.5,104])

    def test_vna_percent_and_fraction_keep_previous_analytical_units(self):
        rows=wp.suggestions(self.layout,'station','1')
        vna=next(row for row in rows if row['role']=='vna')
        for unit, value in (('%',90),('о.е.',.9)):
            with self.subTest(unit=unit):
                vna.update(unit=unit,vna_angle_scale=[30,80])
                setup=wp.confirm(self.layout,'station','1',rows,save=False)
                self.assertNotIn('vna_angle_scale',setup.bindings['vna'])
                frame=self.layout.values.copy()
                frame['B']=value
                canonical=setup.canonical(frame)
                self.assertEqual(canonical.attrs['vna_unit'],'%')
                np.testing.assert_allclose(canonical.vna,90.)

    def test_explicit_pressure_meaning_has_priority_over_legacy_ratio_guess(self):
        from data_loader import prepare_vna_data
        setup=self.setup_book();frame=self.layout.values.copy();setup.recalculate(frame)
        source=setup.canonical(frame);source['p_nk_pa']=10000.
        prepared=prepare_vna_data(source)
        np.testing.assert_allclose(prepared.p,100.)

    def test_coefficients_come_from_current_book(self):
        self.setup_book(save=True)
        fixture(self.path,coefficient=.5)
        self.layout=wp.read_layout(self.path)
        setup=self.setup_book();data=self.layout.values.copy();setup.recalculate(data)
        self.assertEqual(data.I.iloc[0],204)

    def test_mapping_moves_with_unique_header_and_keeps_history(self):
        self.setup_book(save=True)
        book=load_workbook(self.path); sheet=book['Данные'];sheet['A1']='Температура входа';book.save(self.path)
        layout=wp.read_layout(self.path);rows=wp.suggestions(layout,'station','1')
        row=next(row for row in rows if row['column']=='A');row['role']='t';row['unit']='°C'
        wp.confirm(layout,'station','1',rows,save=True)
        data=json.loads(self.store.read_text());self.assertEqual(len(data['profiles']['station|1']['history']),1)
        restored=wp.suggestions(self.layout,'station','1')
        self.assertEqual(next(row for row in restored if row['column']=='A')['role'],'t')

    def test_missing_required_role_rejected(self):
        rows=wp.suggestions(self.layout,'station','1');rows[0]['role']=''
        with self.assertRaisesRegex(ValueError,'Назначьте'):wp.confirm(self.layout,'station','1',rows,save=False)

    def test_duplicate_role_keeps_first_and_preserves_a_computed_helper(self):
        book = load_workbook(self.path)
        sheet = book['Данные']
        sheet['Q1'] = 'Внешний датчик'
        for row in (2, 3, 4):
            sheet[f'Q{row}'] = .7
        book.save(self.path)
        layout = wp.read_layout(self.path)
        rows = wp.suggestions(layout, 'station', '1')
        by_column = {row['column']: row for row in rows}
        by_column['Q'].update(role='gas_density', kind='measured', unit='кг/нм³')
        by_column['N'].update(role='gas_density', kind='computed', unit='о.е.')
        submitted = [by_column['Q'], *(row for row in rows if row['column'] != 'Q')]

        setup = wp.confirm(layout, 'station', '1', submitted)

        self.assertEqual(setup.bindings['gas_density']['column'], 'Q')
        helper = next(row for row in setup.columns if row['column'] == 'N')
        self.assertEqual((helper['role'], helper['kind'], helper['unit']), ('', 'computed', 'о.е.'))
        self.assertIn('N', setup.recipes)
        self.assertEqual(by_column['N']['role'], 'gas_density')
        persisted = {row['column']: row for row in wp.suggestions(layout, 'station', '1')}
        self.assertEqual(persisted['N']['role'], '')
        self.assertEqual(persisted['Q']['role'], 'gas_density')

    def test_import_needs_formula_for_computed_parameters(self):
        with self.assertRaisesRegex(ValueError,'КПД'):wp.validate_recalculation(self.setup_book())

    def test_two_variants_are_visible_and_selection_controls_calculation(self):
        book=load_workbook(self.path);book['Данные']['N2']='=1';book['Данные']['N3']='=0.5';book['Данные']['N4']='=0.5';book.save(self.path)
        layout=wp.read_layout(self.path);rows=wp.suggestions(layout,'station','1')
        self.assertEqual(len(layout.variants['N']),2)
        selected=next(row for row in rows if row['column']=='N')
        self.assertTrue(selected['recipe'])
        setup=wp.confirm(layout,'station','1',rows,save=False);data=layout.values.copy();setup.recalculate(data)
        np.testing.assert_allclose(data.I,[204,206,208])

    def test_embedded_profile_roundtrip_keeps_calculation_without_original_sheets(self):
        setup=self.setup_book();values=self.layout.values.copy();setup.recalculate(values)
        from data_assembly import AssembledData
        data=AssembledData(values,self.layout.headers,0,0,{},[])
        destination=self.root/'result.xlsx'
        save_result_workbook(data,[],destination,book_profile=setup.metadata())
        loaded=wp.read_layout(destination)
        self.assertTrue(loaded.variants)
        fresh=wp.confirm(loaded,'station','1',wp.suggestions(loaded,'station','1'),save=False)
        frame=loaded.values.copy();frame.loc[0,'H']=200;fresh.recalculate(frame)
        self.assertEqual(frame.I.iloc[0],250)

    def test_exported_custom_binding_survives_without_local_mapping_and_large_metadata(self):
        self.layout.headers['A']='Датчик №42'
        rows=wp.suggestions(self.layout,'station','1');rows[0]['role']='t';rows[0]['unit']='°C'
        setup=wp.confirm(self.layout,'station','1',rows,save=False)
        setup.constants.update({f'Группа коэффициентов {i}!A1':i+.5 for i in range(900)})
        frame=self.layout.values.copy();setup.recalculate(frame)
        from data_assembly import AssembledData
        data=AssembledData(frame,setup.import_headers(self.layout.headers),0,0,{},[])
        path=self.root/'portable.xlsx';save_result_workbook(data,[],path,book_profile=setup.metadata())
        layout=wp.read_layout(path)
        restored=wp.confirm(layout,'station','1',wp.suggestions(layout,'station','1'),save=False)
        self.assertEqual(restored.bindings['t']['column'],'A')
        self.assertEqual(restored.constants['Группа коэффициентов 899!A1'],899.5)
        with self.assertRaisesRegex(ValueError,'другой ТЭЦ'):
            wp.confirm(layout,'other_station','1',wp.suggestions(layout,'other_station','1'),save=False)

    def test_import_respects_mapped_date_and_sensor_columns(self):
        setup=self.setup_book()
        raw=pd.DataFrame({'TEMP':[25.,26.]},index=pd.to_datetime(['2026-01-01 00:30','2026-01-01 01:30']))
        with patch('data_assembly._read_sensor_sheet',return_value=raw),patch('data_assembly.source_selection_info',return_value={}):
            merged=assemble_sensor_data(self.path,self.path,'Sheet1',[SensorMapping('TEMP','A')],
                station_id='syz_tec',unit='10',book_setup=setup)
        self.assertEqual(merged.overlap_rows,1);self.assertEqual(len(merged.values),4)
        self.assertEqual(merged.values.loc[pd.Timestamp('2026-01-01 00:30'),'A'],25)
        self.assertEqual(merged.values.loc[pd.Timestamp('2026-01-01 01:30'),'C'],pd.Timestamp('2026-01-01 01:30'))

    def test_import_converts_temperature_before_evaluating_book_formulas(self):
        from unit_conversions import unit_conversion
        book=load_workbook(self.path)
        for row in (2,3,4):book['Данные'][f'N{row}']=f'=A{row}/100'
        book.save(self.path);self.layout=wp.read_layout(self.path)
        setup=self.setup_book()
        dates=pd.to_datetime(['2026-01-01 00:30','2026-01-01 01:30'])
        raw=pd.DataFrame({'TEMP':[77.,86.]},index=dates)
        factor,offset=unit_conversion('°F','°C')
        mapping=SensorMapping('TEMP','A',factor,source_unit='°F',target_unit='°C',offset=offset)
        with patch('data_assembly._read_sensor_sheet',return_value=raw),patch('data_assembly.source_selection_info',return_value={}):
            merged=assemble_sensor_data(self.path,self.path,'Sheet1',[mapping],station_id='syz_tec',unit='10',book_setup=setup)
        setup.recalculate(merged.values,changed_dates=merged.changed_dates)
        np.testing.assert_allclose(merged.values.loc[dates,'A'].astype(float),[25.,30.],atol=1e-12)
        np.testing.assert_allclose(merged.values.loc[dates,'N'].astype(float),[.25,.3],atol=1e-12)
        self.assertEqual(merged.values.loc[pd.Timestamp('2026-01-01'),'A'],20.)

    def test_ready_and_import_export_app_losses_for_station_header_alias(self):
        from data_assembly import AssembledData,apply_economic_columns
        from result_export import read_data_sheet
        book=load_workbook(self.path);book['Данные']['O1']='Перерасход газа';book['Данные']['P1']=None;book.save(self.path)
        layout=wp.read_layout(self.path)
        losses={'row_losses':pd.DataFrame({'date':pd.to_datetime(layout.values.C),'period':[1,1,1],
                                         'fuel_loss_rate':[10.,20.,30.],'power_loss_rate':[1.,2.,3.]})}
        imported=layout.values.copy();imported.index=pd.DatetimeIndex(imported.C)
        data=AssembledData(imported,layout.headers,0,0,{},[]);apply_economic_columns(data,losses)
        ready=read_data_sheet(self.path);ready.apply_economic_result(losses,'C')
        np.testing.assert_allclose(data.values.O,[10,20,30])
        np.testing.assert_allclose(pd.to_numeric(ready.values.iloc[1:,14]),[10,20,30])
        self.assertEqual(data.values.P.iloc[1],10)
        self.assertEqual(ready.values.iat[2,15],10)
        self.assertEqual(data.values.P.iloc[-1],15)
        np.testing.assert_allclose(pd.to_numeric(ready.values.iloc[1:,3]),101)

    def test_adding_confirmed_header_to_unnamed_numeric_column_preserves_values(self):
        from result_export import read_data_sheet
        book=load_workbook(self.path);book['Данные']['A1']=None;book.save(self.path)
        data=read_data_sheet(self.path);before=data.values.iloc[1:,0].copy()
        data.apply_headers({'A':'Температура перед компрессором, °C'})
        self.assertEqual(data.values.iat[0,0],'Температура перед компрессором, °C')
        np.testing.assert_allclose(pd.to_numeric(data.values.iloc[1:,0]),pd.to_numeric(before))

    def test_recalculation_preserves_unchanged_cached_history_with_missing_sensor(self):
        setup=self.setup_book();frame=self.layout.values.copy()
        frame.loc[0,'H']=None;frame.loc[0,'I']=99.;frame.loc[0,'K']=123.;frame.loc[0,'L']=1.2
        changed=pd.DatetimeIndex([frame.loc[1,'C']])
        setup.recalculate(frame,changed_dates=changed)
        self.assertEqual(frame.I.iloc[0],99.)
        self.assertEqual(frame.K.iloc[0],123.)
        self.assertEqual(frame.I.iloc[1],103/.8)

    def test_dated_gas_density_is_used_in_recognized_mass_volume_conversion(self):
        from gas_passport import GasPassport
        book=load_workbook(self.path);sheet=book['Данные'];sheet['J1']='B, кг/с'
        for row in (2,3,4):sheet[f'K{row}']=f'=J{row}*3600/0.7'
        book.save(self.path)
        layout=wp.read_layout(self.path);setup=wp.confirm(layout,'station','1',wp.suggestions(layout,'station','1'),save=False)
        passport=GasPassport('station','1',1.4,35.,3.)
        frame=layout.values.copy();setup.recalculate(frame,passport=passport)
        np.testing.assert_allclose(frame.K,20000*3600/1.4)


if __name__=='__main__':unittest.main()
