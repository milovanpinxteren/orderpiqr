// Confirming a line that has no barcode anyone could scan.
//
// A variant imported without a SKU or a barcode gets an invented product code
// (`woocommerce-8821`) so its orders stay pickable. That code is an internal
// key: no label in the warehouse bears it, so showing it in the picklist told
// the picker to scan something that cannot be scanned, and their only ways out
// were a triple-tap override or declaring the line missing. Neither is true —
// one claims the barcode was confirmed by eye, the other that the item was not
// there. For a whole catalogue without barcodes (a fashion store labels
// nothing) that was every line of every order.
//
// So those rows get a plain, visible confirm button instead, and it sends
// exactly what the triple-tap sends. The server decides whether an assertion
// was an override or an unscannable line, by looking at whether the product
// actually has a scannable code — a client flag would make the measurement
// gameable by the thing being measured.
import {handleManualOverride} from './manualOverride.js';
import {showNotification} from './notifications.js';

const gettext = window.gettext;

// Our own attribute, listened for on document the way shortPick.js listens for
// data-short-code. Deliberately NOT data-product-code: manualOverride.js reads
// that straight off the click target, so a confirm button carrying it would
// make three impatient taps register three separate override picks.
const CONFIRM_ATTRIBUTE = 'data-confirm-code';

document.addEventListener('click', function (event) {
    const button = event.target.closest(`[${CONFIRM_ATTRIBUTE}]`);
    if (!button) return;
    const code = button.getAttribute(CONFIRM_ATTRIBUTE);
    if (!code) return;

    // Guard against a double tap on a line with one unit left: the first tap
    // splices the code out, and handleManualOverride would otherwise record a
    // second pick against a line that is already gone.
    button.disabled = true;

    handleManualOverride(code, {
        notify: (product) => showNotification(
            gettext("Confirmed by hand: %(product)s")
                .replace("%(product)s", product ? product.description : code)),
    });
});
