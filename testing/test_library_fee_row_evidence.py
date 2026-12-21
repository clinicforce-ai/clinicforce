"""Workbook rows retain their exact CPT, payer-column and source associations."""
from io import BytesIO
import hashlib
from unittest.mock import patch
from zipfile import ZipFile

from app.core import library_files
from app.insurance import library_fee_evidence, prebooking_library


def workbook():
    data = BytesIO()
    with ZipFile(data, 'w') as archive:
        archive.writestr('xl/workbook.xml', '<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Fees" r:id="rId1"/><sheet name="Portal" r:id="rId2"/></sheets></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels', '<Relationships><Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
        archive.writestr('xl/worksheets/sheet1.xml', '''<worksheet><sheetData>
          <row r="1"/><row r="2"><c r="B2" t="inlineStr"><is><t>CPT Codes</t></is></c><c r="D2" t="inlineStr"><is><t>Aetna Allowed Fee</t></is></c></row>
          <row r="3"><c r="D3" t="inlineStr"><is><t>Advantange Plan</t></is></c><c r="E3" t="inlineStr"><is><t>Commercial</t></is></c></row>
          <row r="4"><c r="B4"><v>99213.0</v></c><c r="C4" t="inlineStr"><is><t>Office visit</t></is></c><c r="D4"><v>96.33</v></c><c r="E4"><v>75.53</v></c></row>
          <row r="5"><c r="B5"><v>99214</v></c><c r="D5"><v>137.41</v></c><c r="E5"><v>110.32</v></c></row>
          <row r="6"/><row r="7"><c r="B7" t="inlineStr"><is><t>CPT Codes</t></is></c><c r="D7" t="inlineStr"><is><t>Cigna Allowed Fee</t></is></c></row>
          <row r="8"><c r="B8"><v>99213</v></c><c r="D8"><v>81.90</v></c></row>
          <row r="9"><c r="B9"><v>99214</v></c><c r="D9" t="inlineStr"><is><t>Unavailable</t></is></c></row>
        </sheetData><mergeCells><mergeCell ref="D2:E2"/></mergeCells></worksheet>''')
        archive.writestr('xl/worksheets/sheet2.xml', '<worksheet><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Unrelated portal notes</t></is></c></row></sheetData></worksheet>')
    return data.getvalue()


def metadata():
    content = workbook()
    pages, tables = library_files.structured_content(content, 'multiple.xlsx')
    doc = {'id':'workbook', 'practice_id':'clinic', 'label':'Multiple fee schedules', 'filename':'multiple.xlsx',
           'kind':'fee_schedule','payer':'','object_key':'private','sha256':hashlib.sha256(content).hexdigest(),
           'extraction':{'version': library_files.EXTRACTION_VERSION, 'sha256':hashlib.sha256(content).hexdigest(),
                         'pages':pages,'tables':tables,'passages':[]}}
    return content, doc


def test_spreadsheet_text_preview_keeps_original_rows_and_cells():
    _, doc = metadata()
    table_page = doc['extraction']['pages'][1]['text']
    assert '99213.0 | Office visit | 96.33 | 75.53' in table_page
    assert doc['extraction']['tables'][0]['merged_ranges'] == ['D2:E2']
    html = library_files.extraction_preview(doc, doc['extraction'])
    assert '<td>99213.0</td><td>Office visit</td><td>96.33</td><td>75.53</td>' in html
    assert '<th scope="row">4</th>' in html
    assert '<td colspan="2">Aetna Allowed Fee</td>' in html


def test_legacy_cached_extraction_renders_source_merged_headers_without_republishing():
    content, doc = metadata()
    for table in doc['extraction']['tables']:
        table.pop('merged_ranges', None)
    with patch.object(library_files.object_store, 'get_object_bytes', return_value=content), \
         patch.object(library_files.staff_store, 'save_library_extraction') as save:
        html = library_files.extraction_preview(doc, doc['extraction'])
    assert '<td colspan="2">Aetna Allowed Fee</td>' in html
    save.assert_not_called()


def test_unlabelled_multi_payer_workbook_is_discoverable_and_exact_cpt_rows_are_scoped():
    content, doc = metadata()
    with patch.object(prebooking_library.staff_store,'list_library',return_value=[doc]), \
         patch.object(prebooking_library.staff_store,'get_library',return_value=doc), \
         patch.object(prebooking_library.object_store,'get_object_bytes',return_value=content):
        catalog = prebooking_library.document_catalog('clinic', {'displayName':'Aetna'}, {})
        assert len(catalog) == 1
        evidence = prebooking_library.search_document('clinic', catalog['doc_0'], 'pricing', codes=['99213'])
        assert evidence['status']=='read'
        assert [(r['cpt'], r['cell'], r['column_headers'], r['value']) for r in evidence['fee_rows']] == [
            ('99213','D4',['Aetna Allowed Fee','Advantange Plan'],'96.33'),
            ('99213','E4',['Aetna Allowed Fee','Commercial'],'75.53')]
        assert 'Unrelated portal notes' not in str(evidence)
        assert '81.90' not in str(evidence)
        assert prebooking_library.document_catalog('clinic', {'displayName':'Humana'}, {}) == {}
        cigna = prebooking_library.document_catalog('clinic', {'displayName':'Cigna'}, {})
        found = prebooking_library.search_document('clinic',cigna['doc_0'],'pricing',codes=['99213','99214'])
        assert [(r['cpt'],r['cell'],r['value']) for r in found['fee_rows']] == [('99213','D8','81.90'),('99214','D9','Unavailable')]


def test_horizontal_payer_columns_do_not_inherit_unmerged_blanks():
    table = {'locator': 'Sheet fees', 'rows': [
        ['CPT', 'Aetna allowed fee', '', 'Cigna allowed fee'],
        ['99213', '75.53', '777.77', '81.90']]}
    assert [(r['cell'], r['value']) for r in library_fee_evidence.source_rows([table], ['Aetna'], ['99213'])] == [('B2','75.53')]
    assert [(r['cell'], r['value']) for r in library_fee_evidence.source_rows([table], ['Cigna'], ['99213'])] == [('D2','81.90')]


def test_unbranded_medicare_advantage_is_not_original_medicare_and_short_payer_is_exact():
    table = {'locator': 'Sheet fees', 'rows': [['CPT', 'Medicare Advantage allowed fee', 'HPI allowed fee'],
                                                ['99213', '97.00', '85.00']]}
    assert library_fee_evidence.source_rows([table], ['Medicare'], ['99213']) == []
    assert [(r['cell'],r['value']) for r in library_fee_evidence.source_rows([table], ['HPI'], ['99213'])] == [('C2','85.00')]
