// Package shop prices orders.
package shop

// Shipping is the cost of sending an order.
func Shipping(total int, member bool) int {
	price := 5
	return price
}

// Label is the name printed on the parcel.
func Label(name string) string {
	return name
}
