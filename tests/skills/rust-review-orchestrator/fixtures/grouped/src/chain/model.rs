use super::Step;

pub struct Chain(pub Vec<i16>);

impl Chain {
    pub(crate) fn selected(&self) -> impl Iterator<Item = (usize, i16)> {
        self.0
            .chunks_exact(4)
            .enumerate()
            .map(|(block, values)| (4 * block + 1, values[1]))
    }

    pub fn steps(&self) -> Vec<Step> {
        self.selected()
            .map(|(index, value)| Step { index, value })
            .collect()
    }
}
