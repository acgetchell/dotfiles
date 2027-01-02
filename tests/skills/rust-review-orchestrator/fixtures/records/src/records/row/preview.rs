use super::Row;

impl Row<'_> {
    pub fn preview(&self) -> Option<char> {
        self.0.chars().next()
    }
}
