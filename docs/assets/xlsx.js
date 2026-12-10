/*
 * 최소 xlsx 작성기 (외부 라이브러리 없음)
 *
 * xlsx 파일 = XML 파일 몇 개를 zip으로 묶은 것 (Office Open XML).
 *   [Content_Types].xml        : 안에 든 파일들의 종류
 *   _rels/.rels                : 시작 파일(workbook) 위치
 *   xl/workbook.xml            : 시트 목록
 *   xl/_rels/workbook.xml.rels : 시트·스타일 파일 위치
 *   xl/styles.xml              : 글꼴·배경·테두리·날짜 형식
 *   xl/worksheets/sheet1.xml   : 셀 값
 * zip은 압축하지 않는 STORE 방식으로 만든다 (파일이 작아서 압축이 필요 없고, 코드가 단순해진다).
 *
 * 사용: XLSX.build({ sheetName, rows, colWidths, rowHeights }) → Uint8Array
 *   rows      : 행 배열. 행 = 셀 배열, 셀 = { v: 문자열|숫자|Date, s: 스타일 번호 } 또는 null(빈 칸)
 *   Date 값은 KST 벽시계 시각의 엑셀 날짜값으로 저장한다 (보는 PC 시간대와 무관)
 */
"use strict";

const XLSX = (() => {
  // 스타일 번호 (styles.xml의 cellXfs 순서와 같다)
  const S = { DEFAULT: 0, TITLE: 1, NOTE: 2, SECTION: 3, HEAD: 4, TEXT: 5, DATE: 6, CHANGE: 7 };

  const NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"';
  const NS_R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"';
  const XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n';

  // XML 특수문자 이스케이프 + XML에 쓸 수 없는 제어문자 제거 (데이터 때문에 파일이 깨지지 않게)
  function esc(s) {
    return String(s)
      .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, "")
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  // 0 → A, 25 → Z, 26 → AA
  function colName(i) {
    let s = "";
    for (i += 1; i > 0; i = Math.floor((i - 1) / 26)) s = String.fromCharCode(65 + ((i - 1) % 26)) + s;
    return s;
  }

  // 엑셀 날짜값 = 1899-12-30부터 지난 일수. KST 벽시계 기준이므로 UTC에 9시간을 더해 계산
  const KST_OFFSET_MS = 9 * 3600 * 1000;
  const EXCEL_EPOCH_MS = Date.UTC(1899, 11, 30);
  function excelSerial(date) {
    return (date.getTime() + KST_OFFSET_MS - EXCEL_EPOCH_MS) / 86400000;
  }

  function cellXml(cell, ref) {
    if (cell === null || cell === undefined) return "";
    const s = cell.s ? ` s="${cell.s}"` : "";
    const v = cell.v;
    if (v === null || v === undefined || v === "") return cell.s ? `<c r="${ref}"${s}/>` : "";
    // instanceof 대신 태그로 판별: 다른 창(iframe)에서 만든 Date도 날짜로 인식
    if (Object.prototype.toString.call(v) === "[object Date]") return `<c r="${ref}"${s}><v>${excelSerial(v)}</v></c>`;
    if (typeof v === "number" && Number.isFinite(v)) return `<c r="${ref}"${s}><v>${v}</v></c>`;
    // 문자열은 공유 문자열표 대신 셀 안에 바로 쓴다 (inlineStr)
    return `<c r="${ref}"${s} t="inlineStr"><is><t xml:space="preserve">${esc(v)}</t></is></c>`;
  }

  function sheetXml(rows, colWidths, rowHeights) {
    const cols = colWidths.length
      ? "<cols>" + colWidths.map((w, i) =>
          `<col min="${i + 1}" max="${i + 1}" width="${w}" customWidth="1"/>`).join("") + "</cols>"
      : "";
    const body = rows.map((cells, r) => {
      const n = r + 1;
      const ht = rowHeights[n] ? ` ht="${rowHeights[n]}" customHeight="1"` : "";
      const inner = (cells || []).map((c, i) => cellXml(c, colName(i) + n)).join("");
      return `<row r="${n}"${ht}>${inner}</row>`;
    }).join("");
    return XML_HEAD +
      `<worksheet ${NS} ${NS_R}>` +
      '<sheetViews><sheetView workbookViewId="0" showGridLines="0"/></sheetViews>' +
      '<sheetFormatPr defaultRowHeight="16.5"/>' +
      cols + `<sheetData>${body}</sheetData>` +
      '<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>' +
      "</worksheet>";
  }

  const FONT = "맑은 고딕";
  const STYLES = XML_HEAD +
    `<styleSheet ${NS}>` +
    '<numFmts count="1"><numFmt numFmtId="164" formatCode="m&quot;월&quot; d&quot;일&quot; hh:mm"/></numFmts>' +
    '<fonts count="6">' +
      `<font><sz val="10"/><name val="${FONT}"/></font>` +                                  // 0 기본
      `<font><b/><sz val="16"/><color rgb="FF1E3A8A"/><name val="${FONT}"/></font>` +       // 1 제목
      `<font><sz val="9"/><color rgb="FF6B7280"/><name val="${FONT}"/></font>` +            // 2 안내(회색)
      `<font><b/><sz val="12"/><color rgb="FFEA580C"/><name val="${FONT}"/></font>` +       // 3 소제목(주황)
      `<font><b/><sz val="10"/><name val="${FONT}"/></font>` +                              // 4 머리줄
      `<font><b/><sz val="10"/><color rgb="FFDC2626"/><name val="${FONT}"/></font>` +       // 5 변경(빨강)
    "</fonts>" +
    '<fills count="3"><fill><patternFill patternType="none"/></fill>' +
      '<fill><patternFill patternType="gray125"/></fill>' +
      '<fill><patternFill patternType="solid"><fgColor rgb="FFE5E7EB"/><bgColor indexed="64"/></patternFill></fill>' +
    "</fills>" +
    '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>' +
      '<border><left style="thin"><color rgb="FFD1D5DB"/></left><right style="thin"><color rgb="FFD1D5DB"/></right>' +
      '<top style="thin"><color rgb="FFD1D5DB"/></top><bottom style="thin"><color rgb="FFD1D5DB"/></bottom><diagonal/></border>' +
    "</borders>" +
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>' +
    '<cellXfs count="8">' +
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>' +                                       // 0 DEFAULT
      '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>' +                         // 1 TITLE
      '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>' +                         // 2 NOTE
      '<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1"/>' +                         // 3 SECTION
      '<xf numFmtId="0" fontId="4" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>' + // 4 HEAD
      '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>' +                                                // 5 TEXT
      '<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>' + // 6 DATE
      '<xf numFmtId="0" fontId="5" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>' +                                  // 7 CHANGE
    "</cellXfs>" +
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>' +
    "</styleSheet>";

  function packageFiles(sheetName, sheet) {
    return [
      ["[Content_Types].xml", XML_HEAD +
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
        '<Default Extension="xml" ContentType="application/xml"/>' +
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>' +
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' +
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' +
        "</Types>"],
      ["_rels/.rels", XML_HEAD +
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>' +
        "</Relationships>"],
      ["xl/workbook.xml", XML_HEAD +
        `<workbook ${NS} ${NS_R}><sheets><sheet name="${esc(sheetName)}" sheetId="1" r:id="rId1"/></sheets></workbook>`],
      ["xl/_rels/workbook.xml.rels", XML_HEAD +
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>' +
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' +
        "</Relationships>"],
      ["xl/styles.xml", STYLES],
      ["xl/worksheets/sheet1.xml", sheet],
    ];
  }

  // ---------------------------------------------------------------------------
  // zip (STORE, 압축 없음): [로컬 헤더 + 데이터] × n, 중앙 디렉터리, 끝 레코드(EOCD)
  // ---------------------------------------------------------------------------
  const CRC_TABLE = (() => {
    const t = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
      t[n] = c >>> 0;
    }
    return t;
  })();
  function crc32(bytes) {
    let c = 0xFFFFFFFF;
    for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xFF] ^ (c >>> 8);
    return (c ^ 0xFFFFFFFF) >>> 0;
  }

  function zip(files, when) {
    const enc = new TextEncoder();
    // zip 파일 시각은 DOS 형식 (KST 벽시계 기준)
    const k = new Date(when.getTime() + KST_OFFSET_MS);
    const dosTime = (k.getUTCHours() << 11) | (k.getUTCMinutes() << 5) | (k.getUTCSeconds() >> 1);
    const dosDate = ((k.getUTCFullYear() - 1980) << 9) | ((k.getUTCMonth() + 1) << 5) | k.getUTCDate();
    const FLAG_UTF8 = 0x0800;

    const parts = [];
    const central = [];
    let offset = 0;
    for (const [name, text] of files) {
      const nameBytes = enc.encode(name);
      const data = enc.encode(text);
      const crc = crc32(data);

      const local = new DataView(new ArrayBuffer(30));
      local.setUint32(0, 0x04034b50, true);   // 로컬 헤더 서명
      local.setUint16(4, 20, true);           // 필요한 버전 2.0
      local.setUint16(6, FLAG_UTF8, true);
      local.setUint16(8, 0, true);            // 0 = STORE
      local.setUint16(10, dosTime, true);
      local.setUint16(12, dosDate, true);
      local.setUint32(14, crc, true);
      local.setUint32(18, data.length, true); // 압축 크기 = 원래 크기
      local.setUint32(22, data.length, true);
      local.setUint16(26, nameBytes.length, true);
      local.setUint16(28, 0, true);
      parts.push(new Uint8Array(local.buffer), nameBytes, data);

      const cd = new DataView(new ArrayBuffer(46));
      cd.setUint32(0, 0x02014b50, true);      // 중앙 디렉터리 서명
      cd.setUint16(4, 20, true);
      cd.setUint16(6, 20, true);
      cd.setUint16(8, FLAG_UTF8, true);
      cd.setUint16(10, 0, true);
      cd.setUint16(12, dosTime, true);
      cd.setUint16(14, dosDate, true);
      cd.setUint32(16, crc, true);
      cd.setUint32(20, data.length, true);
      cd.setUint32(24, data.length, true);
      cd.setUint16(28, nameBytes.length, true);
      cd.setUint32(42, offset, true);         // 로컬 헤더 위치
      central.push(new Uint8Array(cd.buffer), nameBytes);

      offset += 30 + nameBytes.length + data.length;
    }
    const cdSize = central.reduce((n, p) => n + p.length, 0);
    const end = new DataView(new ArrayBuffer(22));
    end.setUint32(0, 0x06054b50, true);       // 끝 레코드 서명
    end.setUint16(8, files.length, true);
    end.setUint16(10, files.length, true);
    end.setUint32(12, cdSize, true);
    end.setUint32(16, offset, true);

    const all = [...parts, ...central, new Uint8Array(end.buffer)];
    const out = new Uint8Array(all.reduce((n, p) => n + p.length, 0));
    let pos = 0;
    for (const p of all) { out.set(p, pos); pos += p.length; }
    return out;
  }

  function build({ sheetName = "Sheet1", rows, colWidths = [], rowHeights = {}, when = new Date() }) {
    return zip(packageFiles(sheetName, sheetXml(rows, colWidths, rowHeights)), when);
  }

  // 브라우저에서 파일로 저장 (서버 없이 메모리의 바이트를 내려받기)
  function save(bytes, filename) {
    const blob = new Blob([bytes], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  return { S, build, save, excelSerial };
})();
