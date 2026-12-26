from pricing import line_total


def prepare_checkout(lines, member=False, pickup=False):
    """Return a quote in cents and messages for the checkout screen."""
    subtotal = 0
    messages = []
    for line in lines:
        if line["quantity"] > 0:
            if line["available"]:
                amount = line_total(line["quantity"], line["unit_price"])
                if member:
                    if line["category"] == "books":
                        amount -= amount // 10
                    elif line["quantity"] >= 5:
                        amount -= amount // 20
                subtotal += amount
            else:
                messages.append(f'{line["name"]}: unavailable')
        else:
            messages.append(f'{line["name"]}: invalid quantity')

    shipping = 0
    if not pickup and subtotal:
        if subtotal < 5000:
            shipping = 400 if member else 650
        messages.append(f"Delivery: {shipping} cents")
    elif pickup:
        messages.append("Collect at the counter")
    return {"total": subtotal + shipping, "messages": messages}
