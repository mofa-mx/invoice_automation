# Evaluation Suite (`tests/eval`)

This directory is reserved for **offline LLM extraction accuracy evaluation** against manually labeled ground-truth invoices, targeting the product quality bar:

- **Critical field accuracy** (`invoice_number`, `invoice_date`, `total_amount`, `currency`): **≥ 98%**
- **Straight-through processing rate** (`processed` without human intervention): **≥ 90%**

## Recommended Layout

Store private local PDF/image fixtures under `tests/eval/fixtures/` (ignored by `.gitignore` so real financial documents are never committed to a public repository), paired with anonymized ground-truth JSON labels:

```text
tests/eval/
├── fixtures/                  # Git-ignored private PDF/image samples
│   ├── b2b_001.pdf
│   ├── retail_001.pdf
│   └── ...
└── ground_truth/              # Labeled JSON expected outputs
    ├── b2b_001.json
    └── retail_001.json
```

## Required Edge Cases to Cover
1. Blurry or skewed mobile photos / scans (*multimodal vision fallback*)
2. Multi-page invoices (`MAX_PAGES = 10` boundary)
3. Mixed currencies (0-decimal `IDR`/`JPY` vs 2-decimal `USD`/`INR`/`SGD`)
4. Indonesian tax invoices (`e-Faktur`), *tax-inclusive* retail POS receipts (Indomaret/Alfamart), and marketplace orders (Shopee/Tokopedia)
5. Documents containing adversarial *prompt-injection* instructions
