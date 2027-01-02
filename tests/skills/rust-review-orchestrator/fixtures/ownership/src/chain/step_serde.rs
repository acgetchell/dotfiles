use super::Step;

impl Step {
    pub fn encoded_value(&self) -> [u8; 2] {
        self.value.to_le_bytes()
    }
}
