#[cfg(feature = "preview")]
mod preview;

#[derive(Debug, PartialEq)]
pub struct Row<'a>(&'a str);

impl<'a> Row<'a> {
    pub fn text(&self) -> &'a str {
        self.0
    }
}

pub fn read(input: &str) -> Vec<Row<'_>> {
    input
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
        .map(Row)
        .collect()
}
