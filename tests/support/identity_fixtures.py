def declare_backplate_port(pair, device, slot, row):
    """A printed slot and pin belonging to one concrete test INSERT."""
    mapping = pair.evidence["table_mapping"]
    owner = f"OWNER-{pair.pair_id}"
    mapping.update(
        composite_device_instance=device, plugin_slot=slot,
        plugin_slot_authority="same_row_model_and_slot",
        header_text_id=f"{pair.pair_id}-HEADER", header_handle=f"{owner}:VIRTUAL:HEADER",
        plugin_slot_text_id=f"{pair.pair_id}-SLOT", plugin_slot_handle=f"{owner}:VIRTUAL:SLOT",
        middle_text_id=pair.left_text_id, middle_handle=f"{owner}:VIRTUAL:PIN",
        row_number=row, row_number_sequence_valid=True,
        logical_endpoint=pair.left_value, right_value=pair.right_value, right_text_id=pair.right_text_id)
    return pair
