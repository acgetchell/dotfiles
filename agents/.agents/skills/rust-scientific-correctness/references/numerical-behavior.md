# Numerical Behavior

## Audit Numerical Behavior

Distinguish a poorly conditioned problem from an unstable implementation. Identify whether a claimed bound is absolute, relative, forward, backward, or residual-based, and verify that its units and assumptions match the result.

Inspect:

- overflow, underflow, cancellation, absorption, rounding accumulation, and unsafe reassociation
- NaN, infinity, signed zero, subnormal values, and non-finite intermediates
- arithmetic order, fused multiply-add behavior, reduction order, and platform-dependent backends
- tolerance scale, units, monotonicity, validation, and behavior under rescaling
- whether computing an error bound can itself overflow, underflow, or round non-conservatively
- exact-to-inexact conversion, representability, rounding mode, and loss-of-precision contracts
- consistency between approximate classification and exact results near decision boundaries

Do not accept a numeric sentinel, panic, or silent rounding where the public contract requires a typed failure or exact result.

Use `next_down()` and `next_up()` to probe the representable neighbors of
thresholds. Cover the boundary itself and signed zeros separately when their
sign matters. Assess `midpoint` for finite endpoints whose sum can overflow.
Verify rounding and endpoint progress before changing a bisection loop.

Treat floating-point `algebraic_*` operations as a change to the numerical
contract. Their results can vary even within a run. Reject reliance on them
for deterministic reductions, certified error bounds, exact fallback
decisions or memory safety. A faster benchmark cannot establish those properties.
