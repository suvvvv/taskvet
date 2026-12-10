package shop

import "testing"

// Only free shipping and labels are tested: the member discount isn't.
func TestFreeShippingFrom100(t *testing.T) {
	if got := Shipping(100, false); got != 0 {
		t.Fatalf("Shipping(100, false) = %d, want 0", got)
	}
}

func TestSmallOrdersPay5(t *testing.T) {
	if got := Shipping(50, false); got != 5 {
		t.Fatalf("Shipping(50, false) = %d, want 5", got)
	}
}

func TestLabelIsTrimmed(t *testing.T) {
	if got := Label("  Ada "); got != "Ada" {
		t.Fatalf("Label = %q, want %q", got, "Ada")
	}
}
