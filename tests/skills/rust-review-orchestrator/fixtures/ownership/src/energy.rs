use crate::Chain;

impl Chain {
    pub fn energy(&self) -> Vec<(usize, i32)> {
        let mut results = Vec::new();
        for end in (4..=self.0.len()).step_by(4) {
            let index = end - 3;
            results.push((index, i32::from(self.0[index]).pow(2)));
        }
        results
    }
}
