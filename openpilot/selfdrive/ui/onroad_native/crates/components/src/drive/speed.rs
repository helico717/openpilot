//! 현재속도. 화면에서 가장 큰 숫자이고, 자리마다 폭이 같아 값이 바뀌어도 흔들리지 않는다.
//! C3 는 오른쪽에 아무것도 없어 세 자리가 되어도 옆이 밀리지 않는다.

use scene::Painter;

use crate::layout::SpeedBlock;
use crate::{Look, Ui, tokens};

/// C4 는 숫자가 화면을 많이 차지해 조금 가늘게 적는다
const C4_WEIGHT: u16 = 600;

pub fn draw(ui: &Ui<'_>, block: &SpeedBlock, p: &mut Painter<'_>) {
    let s = &block.speed;
    let tracking = tokens::speed::get(ui.device).tracking;
    let look = Look::value(s.size, s.color).tracking(tracking);
    let look = match ui.is_c3() {
        true => look.snug(),
        false => Look { weight: C4_WEIGHT, ..look },
    };
    ui.number(p, &s.text, s.x, s.y, look);
}
