"""Confirmed station/unit workbook bindings and calculation dependencies."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import copy
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

import numpy as np
import pandas as pd
from openpyxl.formula.translate import Translator
from openpyxl.utils import get_column_letter, column_index_from_string

from data_loader import _find_header_row, _map_headers, SHORT_NAMES, RECORD_HOURS
from json_store import read_json, write_json, transaction
from parameter_mapping import parameter_for_header, header_unit
from unit_conversions import canonical_unit, unit_factor, unit_info, unit_conversion, convert_units
from workbook_formulas import FormulaParser, FormulaEvaluator, node_id, references, data_reference_columns
from workbook_corrections import CORRECTION_ROLES, correction_role
from workbook_model import compile_model, calculation_scope
from time_axis import book_date_location, normalize_half_hour_dates, require_unique_dates

MARKER = 'GTU_WORKBOOK_PROFILE_V1'
PROFILE_SHEET = 'Профиль расчёта'
# role: (user-facing label, canonical analysis units)
ROLES = {
    'date':('Дата и время',''), 'hours_input':('Наработка исходная','ч'),
    'ambient_temperature':('Температура окружающего воздуха','°C'),
    'relative_humidity':('Относительная влажность','%'),
    'p_atm_pa':('Атмосферное давление','Па'),
    'p_nk_pa':('Абсолютное давление перед компрессором','Па'),
    'inlet_pressure_drop':('Потеря давления на входе','Па'),
    't':('Температура перед компрессором','°C'),
    'tkk':('Температура за компрессором','°C'),
    'p_kk_mpa':('Давление за компрессором','МПа'),
    'vna':('ВНА','%'), 'rpm':('Частота вращения','об/мин'),
    'power_n':('Измеренная мощность','МВт'),
    'fuel_flow':('Измеренный расход топлива',''),
    'power':('Приведённая мощность','МВт'),
    'fuel':('Приведённый расход топлива','нм³/ч'),
    'fuel_specific':('Приведённый удельный расход',''),
    'eta_compressor':('КПД компрессора','%'), 'pi_k':('Степень повышения давления',''),
    'gas_pressure':('Давление топлива','МПа'),
    'gas_temperature':('Температура топлива','°C'),
    'q_lower':('Теплота сгорания объёмная','МДж/нм³'),
    'gas_q_mass':('Теплота сгорания массовая','МДж/кг'),
    'gas_density':('Плотность газа','кг/нм³'), 'gas_c_h':('Массовое отношение C/H',''),
    'power_factor':('Коэффициент мощности',''),
    'vlo':('Перепад ВЛО','Па'), 'fgo':('Перепад ФГО','Па'),
    'fso':('Перепад ФСО','Па'), 'fto':('Перепад ФТО','Па'), 'fgo_fto':('Перепад ФГО+ФТО','Па'),
    'exhaust_pressure':('Давление уходящих газов','кПа'),
    'exhaust_temperature':('Температура уходящих газов','°C'),
}
ROLES.update(CORRECTION_ROLES)
SENSOR_ROLES = {'ambient_temperature':'ambient_temperature','relative_humidity':'relative_humidity',
    'atmospheric_pressure':'p_atm_pa','inlet_pressure':'p_nk_pa','inlet_pressure_drop':'inlet_pressure_drop',
    'inlet_temperature':'t','outlet_temperature':'tkk','outlet_pressure':'p_kk_mpa',
    'vna':'vna','rpm':'rpm','power':'power_n','fuel_flow':'fuel_flow',
    'fuel_pressure':'gas_pressure','fuel_temperature':'gas_temperature',
    'vlo':'vlo','fgo':'fgo','fso':'fso','fto':'fto','fgo_fto':'fgo_fto',
    'exhaust_pressure':'exhaust_pressure','exhaust_temperature':'exhaust_temperature','power_factor':'power_factor'}
REQUIRED = {'date','t','tkk','vna','p_atm_pa','p_kk_mpa','power','fuel','eta_compressor'}
GAS_INPUT_ROLES = {'gas_density','gas_c_h','gas_q_mass','q_lower'}
_CACHE = {}
_FORMULA_PIECES = re.compile(r'''("(?:[^"]|"")*"|'(?:[^']|'')*')''')
_RELATIVE_REFERENCE = re.compile(r'(?<![\w!$])(\$?[A-Z]{1,3})([0-9]+)')
_COLUMN_PREFIX = re.compile('[A-Z]+')


def profile_path():
    return Path(os.environ.get('LOCALAPPDATA') or Path.home()/'.config')/'GTU_Report/workbook_mapping_profiles.json'


def clean(value):
    return re.sub(r'\s+',' ',str(value or '')).strip().casefold()


@dataclass
class WorkbookLayout:
    path: Path
    header_row: int
    headers: dict
    values: pd.DataFrame
    variants: dict = field(default_factory=dict)
    constants: dict = field(default_factory=dict)
    formula_error: str = ''
    embedded_columns: list = field(default_factory=list)
    embedded_owner: tuple | None = None
    error_columns: set = field(default_factory=set)


def _formulas(path, first_sheet, last_row, literal_errors=None):
    if path.suffix.lower() not in ('.xlsx','.xlsm','.xltx','.xltm'):
        raise ValueError('Для чтения формул сохраните расчётную книгу в .xlsx или .xlsm. Готовые значения можно анализировать и без формул.')
    ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    cell_tag='{'+ns['m']+'}c'
    formula_tag='{'+ns['m']+'}f'
    row_tag='{'+ns['m']+'}row'
    with zipfile.ZipFile(path) as archive:
        workbook=ET.fromstring(archive.read('xl/workbook.xml'))
        first=workbook.find('m:sheets',ns)[0]
        relation=first.attrib['{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id']
        relations=ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
        target=next(item.attrib['Target'] for item in relations if item.attrib['Id']==relation)
        xml_path=target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/'+target)
        shared={}
        with archive.open(xml_path) as stream:
            for _,row in ET.iterparse(stream,events=['end']):
                if row.tag!=row_tag: continue
                rn=int(row.attrib['r'])
                if rn>last_row: break
                for cell in row.iterfind(cell_tag):
                    formula=cell.find(formula_tag)
                    if literal_errors is not None and cell.get('t') == 'e':
                        literal_errors.add(cell.attrib['r'])
                    if formula is None: continue
                    address=cell.attrib['r']; text=formula.text
                    if formula.attrib.get('t')=='shared':
                        key=formula.attrib['si']
                        if text: shared[key]=(address,text,None)
                        elif key in shared:
                            origin,base,translator=shared[key]
                            if translator is None:
                                translator=Translator('='+base,origin=origin)
                                shared[key]=(origin,base,translator)
                            text=translator.translate_formula(address)[1:]
                    if not text: raise ValueError('Не восстановлена общая формула '+address)
                    yield address,rn,text
                row.clear()


def read_layout(path):
    path=Path(path).resolve(); stat=path.stat(); key=(str(path),stat.st_mtime_ns,stat.st_size)
    if key in _CACHE: return copy.deepcopy(_CACHE[key])
    with pd.ExcelFile(path,engine='calamine') as book:
        if not book.sheet_names or str(book.sheet_names[0]).strip()!='Данные':
            raise ValueError('Первый лист основной книги должен называться «Данные».')
        raw=book.parse(book.sheet_names[0],header=None)
        header=_find_header_row(raw.head(25))
        if header is None: header=0
        headers={get_column_letter(i+1):None if pd.isna(value) else str(value) for i,value in enumerate(raw.iloc[header])}
        values=raw.iloc[header+1:].reset_index(drop=True).copy().astype(object)
        values.columns=list(headers)
        layout=WorkbookLayout(path,header,headers,values)
        # Ignore formula footers below the last dated source record, not data gaps.
        date_col=next((c for c,h in headers.items() if clean(h) in ('дата','date','дата/время','дата и время')),None)
        valid=pd.to_datetime(values[date_col],errors='coerce').notna() if date_col else pd.Series(True,index=values.index)
        last=header+2+int(np.flatnonzero(valid)[-1]) if valid.any() else len(raw)
        patterns={}
        literal_errors=set()
        try:
            for address,rn,text in _formulas(path,book.sheet_names[0],last,literal_errors):
                if rn<=header+1: continue
                column=_COLUMN_PREFIX.match(address)[0]
                if column not in headers: continue
                # Normalize only unqualified relative references. Cross-sheet
                # references stay literal; coefficient addresses are never guessed.
                pieces=_FORMULA_PIECES.split(text)
                pattern=''.join(piece if i%2 else _RELATIVE_REFERENCE.sub(
                    lambda m:m[1]+'@'+str(int(m[2])-rn),piece) for i,piece in enumerate(pieces))
                key2=(column,pattern)
                if key2 in patterns:
                    item=patterns[key2]; item['count']+=1
                    item['last_row']=rn
                    continue
                try:
                    node=FormulaParser(text,rn).parse(); error=''
                except (ValueError,IndexError,TypeError) as exc:
                    node=None; error=str(exc)
                structural=(column,node_id(node)) if node else key2
                if structural in patterns:
                    item=patterns[structural]; item['count']+=1; item['last_row']=rn
                    patterns[key2]=item
                    continue
                item={'id':node_id(node) if node else hashlib.sha256(text.encode()).hexdigest(),
                      'formula':text,'node':node,'error':error,'count':1,'first_row':rn,'last_row':rn}
                patterns[key2]=item
                patterns[structural]=item
                layout.variants.setdefault(column,[]).append(item)
        except ValueError as exc:
            layout.formula_error=str(exc)
        for address in literal_errors:
            column=_COLUMN_PREFIX.match(address)[0]
            offset=int(address[len(column):])-header-2
            if 0 <= offset < len(valid) and valid.iloc[offset]:
                layout.error_columns.add(column)
        if PROFILE_SHEET in book.sheet_names and not layout.variants:
            metadata=book.parse(PROFILE_SHEET,header=None)
            if metadata.iat[0,0]==MARKER:
                saved=json.loads(''.join(str(value) for value in metadata.iloc[:,1].dropna()))
                if saved.get('schema_version')!=1: raise ValueError('Неподдерживаемый встроенный профиль расчёта.')
                layout.embedded_columns=saved.get('columns',[])
                layout.embedded_owner=(saved.get('station'),saved.get('unit'))
                for col,item in saved.get('recipes',{}).items():
                    layout.variants[col]=[{**item,'count':len(values),'first_row':header+2,'last_row':last}]
                layout.constants=saved.get('constants',{})
                layout.formula_error=''
        needed={ref[1]+'!'+ref[2] for items in layout.variants.values() for item in items if item['node']
                for ref in references(item['node'],'constant')}
        sheets={}
        for reference in needed:
            sheet,address=reference.rsplit('!',1)
            if reference in layout.constants: continue
            if sheet not in book.sheet_names:
                continue
            if sheet not in sheets: sheets[sheet]=raw if sheet==book.sheet_names[0] else book.parse(sheet,header=None)
            found=re.fullmatch(r'([A-Z]+)([0-9]+)',address)
            row,col=int(found[2])-1,column_index_from_string(found[1])-1
            frame=sheets[sheet]
            if row>=len(frame) or col>=len(frame.columns): continue
            value=frame.iat[row,col]
            if pd.notna(value):
                try: layout.constants[reference]=float(value)
                except (TypeError,ValueError): layout.constants[reference]=str(value)
    for variants in layout.variants.values():
        for item in variants:
            count=item['count']; span=item['last_row']-item['first_row']
            step=span//(count-1) if count>1 and span%(count-1)==0 else 1
            item['step']=item.get('step') or (step if step in (1,2) else 1)
            item['phase']=item.get('phase',item['first_row']%item['step'])
    _CACHE.clear(); _CACHE[key]=copy.deepcopy(layout)
    return layout


def suggested_role(header,station):
    correction=correction_role(header)
    if correction: return correction
    text=clean(header)
    physical=parameter_for_header(header,station)
    if physical in SENSOR_ROLES: return SENSOR_ROLES[physical]
    canonical=_map_headers([header])[0][0]
    for role,names in SHORT_NAMES.items():
        if canonical in names and role in ROLES: return role
    name=text.split(',')[0].strip()
    if name in ('наработка','наработка ч','наработка, ч'): return 'hours_input'
    if name in ('ρ','ρгаза','плотность газа'): return 'gas_density'
    if name in ('c/h','с/н'): return 'gas_c_h'
    return ''


def main_recipe(variants):
    """Only a unique most frequent structure is eligible for automatic use."""
    if not variants: return None
    count=max(item['count'] for item in variants)
    leaders=[item for item in variants if item['count']==count]
    return leaders[0] if len(leaders)==1 else None


def column_variants(layout,column,role):
    variants=layout.variants.get(column,[])
    if variants or role not in CORRECTION_ROLES: return variants
    # Some station books supply an explicitly constant correction as numbers,
    # not formulas (e.g. kPη=1). Expose the proposal for confirmation; never
    # extrapolate a varying, partial or nonnumeric correction this way.
    date_column=next((key for key,header in layout.headers.items()
                      if clean(header) in ('дата','date','дата/время','дата и время')),None)
    if date_column is None: return []
    valid=pd.to_datetime(layout.values[date_column],errors='coerce').notna()
    values=pd.to_numeric(layout.values.loc[valid,column],errors='coerce')
    if values.empty or values.isna().any() or not np.isfinite(values).all() or values.nunique()!=1: return []
    value=float(values.iloc[0]);node=['number',value]
    return [{'id':node_id(node),'formula':f'{value:g}','node':node,'error':'','count':len(values),
             'first_row':layout.header_row+2,'last_row':layout.header_row+1+len(values),
             'step':1,'phase':0,'constant_value':True}]


def suggestions(layout,station,unit):
    data=read_json(profile_path(),{'schema_version':1,'profiles':{}})
    if data.get('schema_version')!=1 or not isinstance(data.get('profiles'),dict):
        raise ValueError('Повреждён справочник основной книги; файл не изменён.')
    owner=data['profiles'].get(f'{station}|{unit}',{})
    signature=hashlib.sha256(json.dumps(sorted(clean(h) for h in layout.headers.values()),ensure_ascii=False).encode()).hexdigest()
    ordered_signature=node_id(list(layout.headers.values()))
    candidates=[*owner.get('history',[]),owner.get('current',{})]
    matched=next((record for record in reversed(candidates) if record.get('ordered_signature')==ordered_signature),None)
    matched=matched or next((record for record in reversed(candidates) if record.get('signature')==signature),None)
    record=matched or owner.get('current',{})
    saved=record.get('columns',[])
    by_position={row['column']:row for row in saved} if record.get('ordered_signature')==ordered_signature else {}
    # Exact unique headers survive moves. Duplicates require manual resolution.
    counts=Counter(clean(h) for h in layout.headers.values() if h)
    old_counts=Counter(clean(row['header']) for row in saved if row.get('header'))
    old={clean(row['header']):row for row in saved if row.get('header') and old_counts[clean(row['header'])]==1}
    embedded_rows=layout.embedded_columns if layout.embedded_owner in (None,(station,str(unit))) else []
    embedded_counts=Counter(clean(row['header']) for row in embedded_rows if row.get('header'))
    embedded={clean(row['header']):row for row in embedded_rows if row.get('header') and embedded_counts[clean(row['header'])]==1}
    # Portable values-only exports no longer contain formulas in preserved
    # helpers. Restore their kinds too, only for a matching ordered layout.
    # Readers may omit completely blank, unassigned trailing columns.
    embedded_positions={row['column']:row for row in embedded_rows} if embedded_rows and all(
        (row['column'] not in layout.headers and not row.get('header') and not row.get('role')) or
        (row['column'] in layout.headers and clean(layout.headers[row['column']]) in {
            clean(row.get('header')),clean(row.get('source_header',row.get('header')))})
        for row in embedded_rows) else {}
    rows=[]
    for col,header in layout.headers.items():
        previous=(old.get(clean(header)) or embedded.get(clean(header))) if header and counts[clean(header)]==1 else (
            by_position.get(col) or embedded_positions.get(col))
        role=previous.get('role','') if previous else suggested_role(header,station)
        # FSO used to have no semantic role and was necessarily a helper.
        # Offer its newly supported role for exact headers on confirmation.
        if previous and previous.get('mapping_version',0)<3 and not role and suggested_role(header,station)=='fso': role='fso'
        # Upgrade old generic correction assignments once. New explicit helper
        # choices carry mapping_version and must remain user-owned thereafter.
        upgraded=bool(previous and not role and not previous.get('mapping_version') and correction_role(header))
        if upgraded: role=correction_role(header)
        if previous is None and not header and col=='A' and layout.headers.get('B')=='Дата': role='hours_input'
        unit_text=previous.get('unit','') if previous else header_unit(header)
        unit_inferred=bool(role and not unit_text and ROLES[role][1])
        if role and not unit_text: unit_text=ROLES[role][1]
        if role=='q_lower' and ('/кг' in unit_text.lower()): role='gas_q_mass'
        # Syz Qнр is stored in MJ/kg despite its volumetric-looking legacy header.
        if role=='q_lower' and any('Результаты!' in item['formula'] and '/' in item['formula'] for item in layout.variants.get(col,[])):
            role='gas_q_mass'; unit_text='МДж/кг'
        variants=column_variants(layout,col,role)
        selected=main_recipe(variants)
        changed=bool(previous and previous.get('recipe') and (selected is None or selected['id']!=previous['recipe']))
        rows.append({'column':col,'header':header or '', 'role':role,'unit':canonical_unit(unit_text) or unit_text,
                     'kind':'service' if role in ('date','hours_input') else previous.get('kind') if previous and not upgraded else ('computed' if variants or role in CORRECTION_ROLES or role in ('power','fuel','fuel_specific','eta_compressor','pi_k','gas_q_mass','gas_c_h') else 'measured'),
                     'recipe':selected['id'] if selected else '', 'variants':variants,'changed':changed,'unit_inferred':unit_inferred,
                     'formula_conflict':bool(variants and selected is None)})
        if role=='vna' and rows[-1]['unit']=='°':
            rows[-1]['vna_angle_scale']=(previous or {}).get('vna_angle_scale')
    # A calculated conversion of measured flow is a helper, not a second sensor.
    for role in set(r['role'] for r in rows if r['role']):
        candidates=[r for r in rows if r['role']==role]
        if len(candidates)<2: continue
        measured=[r for r in candidates if r['kind']=='measured']
        canonical=[r for r in candidates if _map_headers([r['header']])[0][0] in SHORT_NAMES.get('p_nk_pa',[])] if role=='inlet_pressure_drop' else []
        chosen=measured[0] if len(measured)==1 else canonical[0] if len(canonical)==1 else None
        for row in candidates:
            if row is not chosen: row['role']=''
    return rows


def _parse_vna_angle_scale(raw_scale):
    if raw_scale is None:
        return None
    if not isinstance(raw_scale, (list, tuple)) or len(raw_scale)!=2:
        raise ValueError('Укажите два угла ВНА — при 0 и 100 % открытия.')
    ends = [str(value).strip().replace(',', '.') if value is not None else '' for value in raw_scale]
    if not any(ends):
        return None
    try:
        closed, opened = map(float, ends)
    except ValueError as error:
        raise ValueError('Укажите числовые углы ВНА при 0 и 100 % открытия.') from error
    if closed==opened or not np.isfinite([closed, opened, opened-closed]).all():
        raise ValueError('Углы ВНА при 0 и 100 % открытия должны быть конечными и различаться.')
    return [closed, opened]


def _mapping_column_context(column, header, role):
    return f'Лист «Данные», колонка {column} «{header or "Без заголовка"}», параметр «{ROLES[role][0]}».'


@dataclass
class BookSetup:
    station: str
    unit: str
    columns: list
    recipes: dict
    constants: dict
    stamp: tuple
    header_row: int = 0

    @property
    def bindings(self):
        return {row['role']:row for row in self.columns if row.get('role')}

    @property
    def empty_corrections(self):
        return {row['column']: row['header'] or row['column'] for row in self.columns if row.get('empty_correction')}

    @property
    def sensor_columns(self):
        result={parameter:self.bindings[role]['column'] for parameter,role in SENSOR_ROLES.items()
                if role in self.bindings and self.bindings[role]['kind']=='measured'}
        for row in self.columns:
            if row['kind']=='measured' and not row['role'] and row['header']:
                result['aux:'+hashlib.sha256(clean(row['header']).encode()).hexdigest()[:16]]=row['column']
        return result

    def import_headers(self,headers):
        result=dict(headers)
        for row in self.columns:
            if row['role'] and row['unit']:
                label=str(result.get(row['column']) or ROLES[row['role']][0]).split(',',1)[0]
                result[row['column']]=label+', '+row['unit']
        return result

    def require_vna_angle_scale(self):
        row = self.bindings.get('vna')
        if row is None or canonical_unit(row['unit'])!='°':
            return None
        scale = row.get('vna_angle_scale')
        if scale is None:
            context = _mapping_column_context(row['column'], row['header'], 'vna')
            raise ValueError(f'{context} Для расчёта укажите углы при 0 и 100 % открытия '
                             'в маппинге основной книги.')
        return scale

    def canonical(self,values):
        vna_angle_scale = self.require_vna_angle_scale()
        angle_audit = {}
        result=pd.DataFrame(index=values.index)
        for role,row in self.bindings.items():
            if role not in ROLES or role in ('gas_density','gas_c_h','gas_q_mass','rpm','fuel_flow','relative_humidity','inlet_pressure_drop','exhaust_pressure','exhaust_temperature'):
                continue
            source=values[row['column']]
            if role=='date': result[role]=pd.to_datetime(source,errors='coerce'); continue
            result[role]=pd.to_numeric(source,errors='coerce')
            target=ROLES[role][1]
            if role=='vna' and vna_angle_scale is not None:
                closed, opened = vna_angle_scale
                angles = result['vna'].astype(float)
                finite = np.isfinite(angles)
                within_scale = angles.between(min(closed, opened), max(closed, opened))
                result['vna'] = (angles.where(within_scale) - closed) / (opened - closed) * 100
                angle_audit = {
                    'ВНА, угол при 0 %': f'{closed:g}°',
                    'ВНА, угол при 100 %': f'{opened:g}°',
                    'ВНА, углы вне шкалы': int((finite & ~within_scale).sum()),
                    'ВНА, отсутствующие или нечисловые углы': int((~finite).sum()),
                }
            elif row['unit'] and target and role not in ('hours_input','q_lower'):
                result[role] = convert_units(result[role],row['unit'],target)
        if 'p_nk_pa' not in result and 'inlet_pressure_drop' in self.bindings:
            row=self.bindings['inlet_pressure_drop']
            result['p_nk_pa']=pd.to_numeric(values[row['column']],errors='coerce')*unit_factor(row['unit'] or 'Па','Па')
        result['hours']=np.arange(len(values),dtype=float)*RECORD_HOURS
        if 'hours_input' not in result: result['hours_input']=np.nan
        result['excel_row']=np.arange(len(values))+self.header_row+2
        result=result.reset_index(drop=True)
        result.attrs['inlet_pressure_kind']='absolute' if 'p_nk_pa' in self.bindings else 'drop'
        if angle_audit:
            result.attrs['vna_angle_audit'] = angle_audit
        return result

    def audit(self,source):
        dates=pd.to_datetime(source['date'],errors='coerce')
        valid=dates.dropna()
        location=book_date_location(self.stamp[0] if self.stamp else None, self.bindings['date']['column'])
        require_unique_dates(normalize_half_hour_dates(dates), dates, location, source['excel_row'].to_numpy())
        from periods import LOW_POWER
        working=pd.to_numeric(source['power'],errors='coerce')>LOW_POWER
        summary={'датированных строк':int(valid.size),'недатированных строк':int(dates.isna().sum()),
                 'часовой пояс':'не указан в книге' if valid.dt.tz is None else str(valid.dt.tz)}
        summary.update(source.attrs.get('vna_angle_audit', {}))
        for key in ('power','fuel','fuel_specific','eta_compressor'):
            if key in source:
                summary['пропуски '+ROLES[key][0]]=int(pd.to_numeric(source[key],errors='coerce').isna().sum())
        for key in ('vlo','fgo','fso','fto','fgo_fto'):
            if key in source: summary['отрицательные '+key]=int((working & (source[key]<0)).sum())
        return summary

    def metadata(self, *, workbook_gas=False, skip_empty=False):
        headers=self.import_headers({row['column']:row['header'] for row in self.columns})
        columns=[{**row,'source_header':row['header'],'header':headers[row['column']]} for row in self.columns]
        active,recipes=self._calculation_inputs(workbook_gas)
        effective=[{**row,'kind':source['kind']} for row,source in zip(columns,active)]
        scope=calculation_scope(effective,recipes)
        model,column_ids,source_ids=compile_model(effective,{key:recipes[key] for key in scope['calculated']},
                                                 self.constants,self.header_row+2,skip_empty=skip_empty)
        return {'schema_version':1,'station':self.station,'unit':self.unit,'columns':columns,
                'recipes':self.recipes,'constants':self.constants,'calculation_model':model.to_dict(),
                'source_bindings':{'columns':column_ids,'coefficients':source_ids},
                'calculation_plan':scope}

    def _calculation_inputs(self, workbook_gas):
        if not workbook_gas:
            return self.columns, self.recipes
        # In this mode the date-dependent gas fields are inputs to the graph.
        gas_columns = {row['column'] for row in self.columns if row['role'] in GAS_INPUT_ROLES}
        columns = [{**row, 'kind': 'measured'} if row['column'] in gas_columns else row for row in self.columns]
        return columns, {key: value for key, value in self.recipes.items() if key not in gas_columns}

    def recalculate(self,values,*,passport=None,changed_dates=None):
        from workbook_gas import WorkbookGas

        workbook_gas=isinstance(passport,WorkbookGas)
        columns,base_recipes=self._calculation_inputs(workbook_gas)
        overrides={}
        scope=calculation_scope(columns,base_recipes)
        recipes={key:copy.deepcopy(base_recipes[key]) for key in scope['calculated']}
        constants=dict(self.constants)
        if passport is not None:
            from gas_passport import gas_values
            dates=values[self.bindings['date']['column']]
            gas=passport.values(dates) if workbook_gas else gas_values(passport,dates)
            for role,key in (('gas_density','density_kg_per_nm3'),('gas_c_h','carbon_hydrogen_ratio'),('q_lower','q_lower_mj_per_nm3')):
                if role in self.bindings: overrides[self.bindings[role]['column']]=np.asarray(gas[key])
            if 'gas_q_mass' in self.bindings:
                overrides[self.bindings['gas_q_mass']['column']]=gas['q_lower_mj_per_nm3']/gas['density_kg_per_nm3']
            for recipe in recipes.values():
                if recipe.get('gas_density_conversion'):
                    recipe['node'][3]=['constant','Паспорт газа','density']
                    constants['Паспорт газа!density']=gas['density_kg_per_nm3']
        mask=None if changed_dates is None else pd.DatetimeIndex(pd.to_datetime(values[self.bindings['date']['column']])).isin(changed_dates)
        model,column_ids,_=compile_model(columns,recipes,constants,self.header_row+2,skip_empty=True)
        order=model.execution_order([column_ids[key] for key in recipes])
        frame=values.rename(columns=column_ids)
        evaluator=model.evaluator(frame,{column_ids[key]:value for key,value in overrides.items()},mask)
        diagnostics={}
        used={ref[1] for recipe in recipes.values() if recipe['node'] for ref in references(recipe['node'],'data')}
        for column in sorted(used-set(recipes)-self.empty_corrections.keys()):
            if column in values and column not in overrides:
                missing=~np.isfinite(pd.to_numeric(values[column],errors='coerce').to_numpy(dtype=float))
                count=int((missing & evaluator.base_mask).sum())
                if count: diagnostics['Нет входного значения '+column]=count
        calculated={}
        source_columns={identifier:column for column,identifier in column_ids.items()}
        missing_gas={column_ids[column]:~np.isfinite(value) for column,value in overrides.items()} if workbook_gas else {}
        for identifier in order:
            column=source_columns[identifier];recipe=recipes[column]
            result=evaluator.column(identifier)
            if workbook_gas:
                missing=np.zeros(len(values),dtype=bool)
                if recipe.get('gas_density_conversion'):
                    missing |= ~np.isfinite(gas['density_kg_per_nm3'])
                for _,dependency,offset in references(model.recipes[identifier]['node'],'data'):
                    if dependency in missing_gas:
                        unavailable=missing_gas[dependency]
                        missing |= pd.Series(unavailable).shift(-offset, fill_value=True).to_numpy() if offset else unavailable
                if missing.any():
                    result=np.where(missing,np.nan,result)
                    missing_gas[identifier]=missing
                    count=int((missing & evaluator.base_mask).sum())
                    if count: diagnostics['Нет газовых данных для '+column]=count
            # Every-second-row summaries keep the workbook's established phase.
            step=recipe.get('step') or 1; phase=recipe.get('phase') or 0
            if step>1:
                result=result.copy(); result[(np.arange(len(values))+self.header_row+2)%step!=phase]=np.nan
            calculated[column]=result
        for column,result in calculated.items():
            if mask is None: values[column]=result
            else:
                changed=evaluator.change_mask(column_ids[column])
                values[column]=values[column].astype(object)
                values.loc[changed,column]=result[changed]
        for column,value in overrides.items():
            if mask is None: values[column]=value
            else:
                values[column]=values[column].astype(object)
                values.loc[mask,column]=np.asarray(value)[mask]
        return {**dict(evaluator.errors),**diagnostics}


def calculation_recipes(layout, columns):
    """Shared selection for confirmation, formula preview and exported profiles."""
    columns=copy.deepcopy(columns);recipes={}
    date_col=next((row['column'] for row in columns if row['role']=='date'),None)
    dated=(pd.to_datetime(layout.values[date_col],errors='coerce').notna() if date_col is not None else None)
    for row in columns:
        col=row['column'];role=row.get('role','');kind=row['kind']
        variants=column_variants(layout,col,role)
        selected=main_recipe(variants)
        # Legacy loss formulas are intentionally excluded: the app owns them.
        loss=any(word in clean(layout.headers[col]) for word in ('недовыработка','перерасход'))
        if kind=='computed' and selected and role not in ('date','hours_input') and not loss:
            recipes[col]={k:selected.get(k) for k in ('id','formula','node','error','step','phase','count','constant_value')}
            node=selected['node']; info=unit_info(row.get('unit',''))
            # Recognized mass-to-normal-volume conversion; this is not a
            # dimensionless correction factor. The passport supplies density.
            if node and node[:2]==['binary','/'] and node[3][0]=='number' and 0<node[3][1]<5:
                if '3600.0' in json.dumps(node[2]) and info and info['dimension']=='normal_volume_flow':
                    recipes[col]['gas_density_conversion']=True
        row.update(recipe=selected['id'] if selected else '',formula_conflict=bool(variants and selected is None))
        row.pop('formula_error',None)
        if variants and all(item.get('error') for item in variants):
            row['formula_error']=variants[0]['error']
        row.pop('empty_correction',None)
        is_correction=role in CORRECTION_ROLES or (not role and correction_role(layout.headers[col]))
        if (is_correction and not variants and not layout.formula_error and col not in layout.error_columns
                and dated is not None and dated.any()):
            values=layout.values.loc[dated,col]
            if values.isna().all() or values.fillna('').astype(str).str.strip().eq('').all():
                row['empty_correction']=True
        row.pop('excluded_calculation',None)
    excluded={col for col,h in layout.headers.items() if any(word in clean(h) for word in ('недовыработка','перерасход'))}
    service={row['column'] for row in columns if row['role'] in ('date','hours_input')}
    summary_dependencies={}
    for row in columns:
        col=row['column']
        if row['role'] or col not in recipes:
            continue
        # A summary may occupy a few cells beside dated measurements. Its most
        # frequent expression can reference its own earlier subtotal, hiding
        # the loss dependency in a less frequent, unsupported SUMIF initializer.
        dependencies=[data_reference_columns(item['formula']) for item in layout.variants.get(col,[])]
        if dependencies and all(item is not None for item in dependencies):
            summary_dependencies[col]=set().union(*dependencies)
    # Blank-headed averages/footers of the legacy losses must not run either.
    changed=True
    while changed:
        changed=False
        for col,item in list(recipes.items()):
            selected_loss=item['node'] and any(ref[1] in excluded for ref in references(item['node'],'data'))
            dependencies=summary_dependencies.get(col,set())
            loss_only_summary=bool(dependencies & excluded) and not (dependencies-excluded-service-{col})
            if selected_loss or loss_only_summary:
                excluded.add(col); del recipes[col]; changed=True
    for row in columns:
        if row['column'] in excluded:
            row['excluded_calculation']='legacy_losses'
    # Any unsupported formula with no semantic role is a preserved helper;
    # reject it only if a required calculation actually depends on it.
    for col,item in list(recipes.items()):
        if item['error'] and not next(row['role'] for row in columns if row['column']==col):
            excluded.add(col); del recipes[col]
    scope=calculation_scope(columns,recipes)
    return columns,{key:recipes[key] for key in scope['calculated']}


def confirm(layout,station,unit,rows,*,save=True):
    if layout.embedded_owner and layout.embedded_owner!=(station,str(unit)):
        raise ValueError('Встроенный профиль расчёта относится к другой ТЭЦ или ГТУ.')
    if len(rows)!=len(layout.headers) or {r.get('column') for r in rows}!=set(layout.headers):
        raise ValueError('Набор колонок изменился. Повторно откройте проверку книги.')
    columns=[];assigned=set()
    for row in rows:
        col=row['column'];role=row.get('role','');kind=row.get('kind','measured')
        if role and role not in ROLES: raise ValueError('Неизвестный параметр '+role)
        if role in assigned: raise ValueError('Параметр назначен дважды: '+ROLES[role][0])
        if role: assigned.add(role)
        source_unit=str(row.get('unit','')).strip();target_unit=ROLES.get(role,('',''))[1]
        is_vna_angle = role=='vna' and canonical_unit(source_unit)=='°'
        try:
            if is_vna_angle:
                source_unit = '°'
                scale = _parse_vna_angle_scale(row.get('vna_angle_scale'))
            elif source_unit and target_unit and role not in ('hours_input','q_lower','gas_q_mass','gas_density','fuel_specific'):
                unit_conversion(source_unit,target_unit)
        except ValueError as error:
            context = _mapping_column_context(col, layout.headers[col], role)
            raise ValueError(f'{context} {error}') from error
        if role in ('date','hours_input'): kind='service'
        if kind not in ('measured','computed','service'): raise ValueError('Неизвестный тип колонки '+col)
        if kind=='service' and role not in ('date','hours_input'):
            raise ValueError('Служебный тип предназначен только для даты и наработки: '+col)
        if role in CORRECTION_ROLES and kind!='computed':
            raise ValueError('Поправка должна иметь расчётный тип: '+col)
        columns.append({'column':col,'header':layout.headers[col] or '', 'role':role,
                        'unit':source_unit,'kind':kind,'mapping_version':3})
        if is_vna_angle:
            columns[-1]['vna_angle_scale'] = scale
    columns,recipes=calculation_recipes(layout,columns)
    missing=REQUIRED-assigned
    if not assigned.intersection({'p_nk_pa','inlet_pressure_drop'}): missing.add('p_nk_pa')
    if missing: raise ValueError('Назначьте параметры: '+', '.join(ROLES[k][0] for k in sorted(missing)))
    setup=BookSetup(station,str(unit),columns,recipes,copy.deepcopy(layout.constants),
        (str(layout.path),layout.path.stat().st_mtime_ns,layout.path.stat().st_size),layout.header_row)
    if save:
        with transaction():
            data=read_json(profile_path(),{'schema_version':1,'profiles':{}})
            owner=data['profiles'].setdefault(f'{station}|{unit}',{'history':[]})
            signature=hashlib.sha256(json.dumps(sorted(clean(h) for h in layout.headers.values()),ensure_ascii=False).encode()).hexdigest()
            current={'columns':columns,'signature':signature,'ordered_signature':node_id(list(layout.headers.values())),
                     'updated_at':datetime.now(timezone.utc).isoformat(timespec='seconds')}
            if owner.get('current') and owner['current']['columns']!=columns: owner['history'].append(owner['current'])
            owner['current']=current
            write_json(profile_path(),data)
    return setup


def validate_recalculation(setup, *, workbook_gas=False):
    columns,recipes=setup._calculation_inputs(workbook_gas)
    scope=calculation_scope(columns,recipes)
    active={key:recipes[key] for key in scope['calculated']}
    needed=set(scope['targets'])|set(scope['calculated'])
    needed.update(ref[1] for recipe in active.values() if recipe['node']
                  for ref in references(recipe['node'],'data'))
    for row in columns:
        if row['column'] not in needed: continue
        if row.get('formula_conflict') and row['kind']=='computed':
            if row.get('formula_error'):
                raise ValueError(f"Колонка {row['column']}: {row['formula_error']}")
            raise ValueError('Колонка '+row['column']+': разные формулы встречаются одинаково часто. Уточните основную зависимость в исходной книге.')
        if row['role'] in CORRECTION_ROLES and row['column'] not in recipes and not row.get('empty_correction'):
            raise ValueError('Для поправки '+ROLES[row['role']][0]+' ('+row['column']+') нет формулы или подтверждённой полной постоянной колонки.')
    for column,recipe in active.items():
        if recipe.get('error') or recipe.get('node') is None:
            raise ValueError(f"Колонка {column}: {recipe.get('error') or 'нет поддерживаемой формулы'}")
        for reference in references(recipe['node'],'constant'):
            key=reference[1]+'!'+reference[2]
            # The graph compiler checks whether a blank fixed correction can be omitted.
            if (key not in setup.constants and not (reference[1]=='Данные'
                    and _COLUMN_PREFIX.match(reference[2])[0] in setup.empty_corrections)):
                raise ValueError('В текущей книге отсутствует коэффициент '+key)
        for reference in references(recipe['node'],'data'):
            row=next((r for r in columns if r['column']==reference[1]),None)
            if row is None:
                raise ValueError(f"Для {column} не найден входной столбец {reference[1]}.")
            if (row and row['kind']=='computed' and row['role'] not in ('date','hours_input')
                    and row['column'] not in recipes and not row.get('empty_correction')):
                raise ValueError(f"Для {column} нужна неподдерживаемая формула {row['column']}.")
    for role,row in setup.bindings.items():
        required=role in ('power','fuel','fuel_specific','eta_compressor') or (
            row['kind']=='computed' and role not in GAS_INPUT_ROLES)
        if required and row['column'] not in recipes and not row.get('empty_correction'):
            raise ValueError('Для новых строк нет формулы: '+ROLES[role][0]+'. Нужна книга с формулами либо встроенным профилем расчёта.')
    model,column_ids,_=compile_model(columns,active,setup.constants,setup.header_row+2,skip_empty=True)
    model.execution_order([column_ids[key] for key in scope['calculated']])
