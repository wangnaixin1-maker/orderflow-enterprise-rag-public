# Purchase and inspection field notes

## Purchase workflow

- Verify SKU LAB-A-001 before approval.
- Record the material code MAT-101.

1. Confirm the order.
2. Reserve the approved quantity.

```python
if order.status == "CONFIRMED":
    reserve(order.sku)
```

## Equipment checks

Special symbols: # @ & < > [ ] { } | \ and 中文标记。

Long paragraph anchor: Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. Inventory evidence must preserve source order, exact symbols, and the distinction between on-hand and reserved quantity. END-OF-LONG-PARAGRAPH.
