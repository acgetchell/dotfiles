use records_fixture::{Row, count, read};

#[test]
fn retained_records() {
    let input = " \t# heading\r\n  one # two \r\n\t \nβ\none # two";
    let rows: Vec<Row<'_>> = read(input);
    let expected = ["one # two", "β", "one # two"];
    assert!(rows.iter().map(Row::text).eq(expected));
    assert_eq!(count(input), expected.len());
    assert_eq!(count("  # empty\n  \n"), 0);
}

#[cfg(feature = "preview")]
#[test]
fn unicode_preview() {
    assert_eq!(read(" βeta")[0].preview(), Some('β'));
}
