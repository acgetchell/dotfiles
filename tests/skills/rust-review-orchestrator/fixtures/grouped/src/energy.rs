use crate::Chain;

impl Chain {
    pub fn energy(&self) -> Vec<(usize, i32)> {
        self.selected()
            .map(|(index, value)| (index, i32::from(value).pow(2)))
            .collect()
    }
}
