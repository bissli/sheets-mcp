"""Tools that read, write, append and clear cell values.
"""
import hashlib
import json
from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sheets_mcp import a1
from sheets_mcp.formulas import refuse_url_functions
from sheets_mcp.google import Clients, batch_update, get_spreadsheet
from sheets_mcp.google import tab_properties

CellValue = str | int | float | bool | None
Render = Literal['values', 'formatted', 'formulas']

PAGE_BYTES = 60_000
APPEND_KEY_METADATA = 'sheets_mcp.append_key'
APPEND_KEYS_KEPT = 300
RENDER_OPTIONS = {
    'values': 'UNFORMATTED_VALUE',
    'formatted': 'FORMATTED_VALUE',
    'formulas': 'FORMULA',
    }


class RangeValues(BaseModel):
    """One block of a write_ranges call.
    """

    model_config = ConfigDict(extra='forbid')

    range: str
    values: list[list[CellValue]]


def row_bytes(row: list) -> int:
    """Size of row as compact JSON, plus one for the separating comma.
    """
    return len(json.dumps(row, separators=(',', ':'), ensure_ascii=False)) + 1


def read_range(
        clients: Clients,
        spreadsheet_id: str,
        range_a1: str,
        render: Render = 'values',
        offset: int | None = None) -> dict:
    """Read the values of one range, a page at a time.

    Parameters
    ----------
    clients : Clients
        Google clients; the server passes them.
    spreadsheet_id : str
        Spreadsheet id from list_files or a Sheets URL.
    range_a1 : str
        A1 range with its tab: 'Data!A1:F500', "'Q3 Model'!B2:F40". An
        open range reads to the last row with data: 'Data!A:F', 'Data!A2:F',
        or 'Data' for the whole tab. Each page reads the range from offset
        to its end, so page a very large tab by bounded ranges.
    render : {'values', 'formatted', 'formulas'}, default 'values'
        'values' gives numbers as numbers and dates as shown. 'formatted'
        gives every cell as the text the Sheets UI shows. 'formulas' gives
        each formula's text instead of its result.
    offset : int, optional
        next_offset from the previous page, a row inside the range. Omit it
        for the first page.

    Returns
    -------
    dict
        'range' is the A1 range of the rows returned. 'values' is a list of
        rows; an empty cell is '' and a row's trailing empty cells are
        left out. 'next_offset' is the row to pass as offset for the next
        page, or None after the last page.

    Examples
    --------
    read_range(spreadsheet_id='1AbC', range_a1='Data!A1:F')
    -> {'range': "'Data'!A1:F310", 'values': [['Name', 'Price'], ...],
        'next_offset': 311}
    """
    cell_range = a1.parse_range(range_a1)
    window = cell_range
    if offset is not None:
        if (offset < (cell_range.first_row or 1)
            or cell_range.last_row and offset > cell_range.last_row):
            raise ValueError(f'offset {offset} is outside {range_a1}')
        window = replace(cell_range, first_row=offset)
    if window.first_row and window.last_row is None and window.first_column is None:
        # 'Tab!5:' is not A1, so a whole-tab read past row 1 names its
        # columns.
        grid = tab_properties(clients, spreadsheet_id, window.tab)['gridProperties']
        window = replace(window, first_column=1, last_column=grid['columnCount'])
    rows = clients.sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=a1.to_a1(window),
        valueRenderOption=RENDER_OPTIONS[render],
        dateTimeRenderOption='FORMATTED_STRING').execute().get('values', [])
    page = []
    page_bytes = 0
    for row in rows:
        size = row_bytes(row)
        if page and page_bytes + size > PAGE_BYTES:
            break
        page.append(row)
        page_bytes += size
    first_row = window.first_row or 1
    page_range = replace(
        cell_range, first_row=first_row, last_row=first_row + max(len(page), 1) - 1)
    return {
        'range': a1.to_a1(page_range),
        'values': page,
        'next_offset': first_row + len(page) if len(page) < len(rows) else None,
        }


def read_blocks(
        clients: Clients,
        spreadsheet_id: str,
        ranges: list[str],
        render: Render = 'values',
        serial_dates: bool = False) -> list[list[list]]:
    """Every row of each range, read in one call with no page cut.

    Parameters
    ----------
    clients : Clients
        Google clients.
    spreadsheet_id : str
        Spreadsheet id.
    ranges : list of str
        A1 ranges or named ranges, sent to Google unchanged, so a tab
        title with a space needs its quotes: "'Q3 Model'!A1:F40". Google
        fails the whole call when any range does not parse.
    render : {'values', 'formatted', 'formulas'}, default 'values'
        As in read_range.
    serial_dates : bool, default False
        Give a date or time as its serial number, such as 46000.5. False
        gives it as the text the Sheets UI shows. Ignored for 'formatted'.

    Returns
    -------
    list of list of list
        One list of rows per range, in the order of ranges; [] for a range
        with no values. An empty cell before a value is '', and a row's
        trailing empty cells are left out.
    """
    date_option = 'SERIAL_NUMBER' if serial_dates else 'FORMATTED_STRING'
    reply = clients.sheets.spreadsheets().values().batchGet(
        spreadsheetId=spreadsheet_id,
        ranges=ranges,
        valueRenderOption=RENDER_OPTIONS[render],
        dateTimeRenderOption=date_option).execute()
    return [block.get('values', []) for block in reply.get('valueRanges', [])]


def write_ranges(
        clients: Clients,
        spreadsheet_id: str,
        data: list[RangeValues],
        parse: bool = True) -> dict:
    """Write values into one or more ranges in one call.

    Parameters
    ----------
    clients : Clients
        Google clients; the server passes them.
    spreadsheet_id : str
        Spreadsheet id from list_files or a Sheets URL.
    data : list of {'range': str, 'values': list of rows}
        Each range is A1 with its tab, and its values fill it row by row
        from its top-left cell. A single cell such as 'Data!A1' takes a
        block of any size; a bounded range smaller than its values is
        refused by Google. A None value leaves its cell as it is, and ''
        clears it.
    parse : bool, default True
        True parses each string as if typed in the Sheets UI: '=SUM(A1:A3)'
        becomes a formula and '12%' a number. False stores strings as
        text. A parsed formula that calls IMPORTXML, IMPORTHTML,
        IMPORTDATA, IMPORTFEED, IMPORTRANGE or IMAGE is refused.

    Returns
    -------
    dict
        'updated_ranges' lists the A1 ranges written, and 'updated_cells'
        counts their cells.

    Examples
    --------
    write_ranges(spreadsheet_id='1AbC', data=[
        {'range': 'Data!A1:B2', 'values': [['Name', 'Price'], ['ACME', 12.5]]},
        {'range': 'Data!D1', 'values': [['=SUM(B2:B100)']]}])
    -> {'updated_ranges': ['Data!A1:B2', 'Data!D1'], 'updated_cells': 5}
    """
    blocks = [
        block.model_copy(update={'range': a1.to_a1(a1.parse_range(block.range))})
        for block in data
        ]
    return write_blocks(clients, spreadsheet_id, blocks, parse)


def write_blocks(
        clients: Clients,
        spreadsheet_id: str,
        data: list[RangeValues],
        parse: bool = True) -> dict:
    """Write values into ranges sent to Google unchanged, in one call.

    Parameters
    ----------
    clients : Clients
        Google clients.
    spreadsheet_id : str
        Spreadsheet id.
    data : list of RangeValues
        Each range is an A1 range or a named range, sent as given, so a
        tab title with a space needs its quotes: "'Q3 Model'!A1". A None
        value leaves its cell as it is, and '' clears it.
    parse : bool, default True
        As in write_ranges, URL-fetching formulas refused.

    Returns
    -------
    dict
        As write_ranges returns.
    """
    body_data = []
    for block in data:
        if parse:
            for row in block.values:
                for value in row:
                    refuse_url_functions(value)
        body_data.append({'range': block.range, 'values': block.values})
    reply = clients.sheets.spreadsheets().values().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={
            'valueInputOption': 'USER_ENTERED' if parse else 'RAW',
            'data': body_data,
            }).execute()
    responses = reply.get('responses', [])
    return {
        'updated_ranges': [response['updatedRange'] for response in responses],
        'updated_cells': reply.get('totalUpdatedCells', 0),
        }


def append_rows(
        clients: Clients,
        spreadsheet_id: str,
        tab: str,
        rows: list[list[CellValue]],
        parse: bool = True) -> dict:
    """Add rows below the table of data on a tab.

    Parameters
    ----------
    clients : Clients
        Google clients; the server passes them.
    spreadsheet_id : str
        Spreadsheet id from list_files or a Sheets URL.
    tab : str
        Tab title, matched exactly.
    rows : list of rows
        Sheets finds the table that starts at the tab's first cell with
        data, and each row starts in the table's first column. Rows are
        inserted, so nothing below the table is overwritten.
    parse : bool, default True
        As in write_ranges: True parses strings as typed in the Sheets UI
        and refuses URL-fetching formulas; False stores text.

    Returns
    -------
    dict
        'updated_range' is the A1 range the new rows fill, and
        'updated_rows' the count of rows Sheets wrote.

    Examples
    --------
    append_rows(spreadsheet_id='1AbC', tab='Log', rows=[['2026-11-18', 4]])
    -> {'updated_range': 'Log!A42:B42', 'updated_rows': 1}
    """
    if parse:
        for row in rows:
            for value in row:
                refuse_url_functions(value)
    reply = clients.sheets.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=a1.quote_tab(tab),
        valueInputOption='USER_ENTERED' if parse else 'RAW',
        insertDataOption='INSERT_ROWS',
        body={'values': rows}).execute()
    updates = reply['updates']
    return {
        'updated_range': updates['updatedRange'],
        'updated_rows': updates.get('updatedRows', 0),
        }


def raw_cell(value: CellValue) -> dict:
    """The CellData that stores value as typed, so text is never parsed.
    """
    if value is None:
        return {}
    if isinstance(value, bool):
        return {'userEnteredValue': {'boolValue': value}}
    if isinstance(value, int | float):
        return {'userEnteredValue': {'numberValue': value}}
    return {'userEnteredValue': {'stringValue': value}}


def append_rows_once(
        clients: Clients,
        spreadsheet_id: str,
        tab: str,
        rows: list[list[CellValue]],
        append_key: str) -> dict:
    """Add rows after a tab's last row with data, once per append_key.

    Parameters
    ----------
    clients : Clients
        Google clients.
    spreadsheet_id : str
    tab : str
        Tab title, matched exactly.
    rows : list of rows
        Stored as typed, as append_rows with parse=False stores them, so a
        string starting with '=' stays text. None leaves a cell empty.
    append_key : str
        Names this append, such as a batch id. A second call with a
        key the tab already holds writes nothing.

    Returns
    -------
    dict
        'updated_rows', the count of rows written, and 'already_appended',
        True when the key was found and nothing was written.

    Notes
    -----
    - The tab keeps the last APPEND_KEYS_KEPT keys, so a key older than
      that appends again.
    - Two calls in flight at once with one key can both append.

    Examples
    --------
    append_rows_once(spreadsheet_id='1AbC', tab='Log', rows=[['tue', 2]],
                     append_key='run-2026-11-26')
    -> {'updated_rows': 1, 'already_appended': False}
    """
    sheet_id = tab_properties(clients, spreadsheet_id, tab)['sheetId']
    digest = hashlib.sha256(append_key.encode('utf-8')).hexdigest()[:24]
    reply = get_spreadsheet(
        clients, spreadsheet_id,
        'sheets(properties.sheetId,'
        'developerMetadata(metadataId,metadataKey,metadataValue))')
    kept = []
    for sheet in reply.get('sheets', []):
        if sheet['properties'].get('sheetId', 0) != sheet_id:
            continue
        for entry in sheet.get('developerMetadata', []):
            if entry.get('metadataKey') != APPEND_KEY_METADATA:
                continue
            sequence, kept_digest = entry['metadataValue'].split(' ', 1)
            kept.append((int(sequence), kept_digest, entry['metadataId']))
    if digest in {kept_digest for _, kept_digest, _ in kept}:
        return {'updated_rows': 0, 'already_appended': True}
    kept.sort()
    # The rows and the key go in one batchUpdate, which Google applies
    # whole or not at all, so a failed call leaves neither.
    requests = [
        {'appendCells': {
            'sheetId': sheet_id,
            'rows': [{'values': [raw_cell(value) for value in row]} for row in rows],
            'fields': 'userEnteredValue',
            }},
        {'createDeveloperMetadata': {'developerMetadata': {
            'metadataKey': APPEND_KEY_METADATA,
            'metadataValue': f'{kept[-1][0] + 1 if kept else 1:012d} {digest}',
            'location': {'sheetId': sheet_id},
            'visibility': 'PROJECT',
            }}},
        ]
    requests.extend(
        {'deleteDeveloperMetadata': {'dataFilter': {'developerMetadataLookup': {
            'metadataId': metadata_id}}}}
        for _, _, metadata_id in kept[:max(0, len(kept) + 1 - APPEND_KEYS_KEPT)])
    batch_update(clients, spreadsheet_id, requests)
    return {'updated_rows': len(rows), 'already_appended': False}


def clear_ranges(clients: Clients, spreadsheet_id: str, ranges: list[str]) -> dict:
    """Clear the values of one or more ranges, keeping their formatting.

    Parameters
    ----------
    clients : Clients
        Google clients; the server passes them.
    spreadsheet_id : str
        Spreadsheet id from list_files or a Sheets URL.
    ranges : list of str
        A1 ranges with their tabs. 'Data' clears the whole tab.

    Returns
    -------
    dict
        'cleared_ranges' lists the A1 ranges cleared.

    Examples
    --------
    clear_ranges(spreadsheet_id='1AbC', ranges=['Data!A2:F'])
    -> {'cleared_ranges': ["'Data'!A2:F1000"]}
    """
    targets = [a1.to_a1(a1.parse_range(text)) for text in ranges]
    reply = clients.sheets.spreadsheets().values().batchClear(
        spreadsheetId=spreadsheet_id, body={'ranges': targets}).execute()
    return {'cleared_ranges': reply.get('clearedRanges', [])}
