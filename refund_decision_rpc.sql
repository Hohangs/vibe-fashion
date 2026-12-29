-- 검토용: DB 관리자가 별도로 적용하기 전에는 실행되지 않습니다.
-- 상태만 기록하며 실제 결제 취소, 환불, 재고 또는 매출 변경은 하지 않습니다.
BEGIN;

CREATE FUNCTION public.decide_refund(
    p_refund_id uuid,
    p_admin_id uuid,
    p_decision text,
    p_admin_memo text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $function$
DECLARE
    v_role text;
    v_order_id uuid;
    v_order public.orders%ROWTYPE;
    v_refund public.refunds%ROWTYPE;
    v_amount numeric;
    v_memo text;
    v_order_status text;
    v_count integer;
BEGIN
    IF p_refund_id IS NULL OR p_admin_id IS NULL
       OR p_decision IS NULL OR p_decision NOT IN ('approved', 'rejected') THEN
        RAISE EXCEPTION USING ERRCODE = 'V0400', MESSAGE = '입력 내용을 확인해 주세요.';
    END IF;
    IF p_decision = 'rejected' THEN
        v_memo := pg_catalog.btrim(p_admin_memo, E' \t\n\r\f' || pg_catalog.chr(11));
        IF v_memo IS NULL OR pg_catalog.length(v_memo) NOT BETWEEN 1 AND 500 THEN
            RAISE EXCEPTION USING ERRCODE = 'V0400', MESSAGE = '반려 사유를 확인해 주세요.';
        END IF;
    ELSE
        v_memo := NULL;
    END IF;

    SELECT role INTO v_role FROM public.profiles WHERE id = p_admin_id FOR SHARE;
    IF NOT FOUND OR v_role IS DISTINCT FROM 'admin' THEN
        RAISE EXCEPTION USING ERRCODE = 'V0403', MESSAGE = '관리자 권한을 확인할 수 없습니다.';
    END IF;

    -- 주문 식별만 먼저 읽고, 신청 RPC와 동일하게 주문 후 해당 신청들을 잠급니다.
    SELECT order_id INTO v_order_id FROM public.refunds WHERE id = p_refund_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'V0404', MESSAGE = '환불 신청을 찾을 수 없습니다.';
    END IF;
    SELECT * INTO v_order FROM public.orders WHERE id = v_order_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'V0409', MESSAGE = '주문 정보를 확인할 수 없습니다.';
    END IF;
    PERFORM r.id FROM public.refunds AS r WHERE r.order_id = v_order_id ORDER BY r.id FOR UPDATE;
    SELECT * INTO v_refund FROM public.refunds WHERE id = p_refund_id AND order_id = v_order_id;
    IF NOT FOUND OR v_order.profile_id IS NULL OR v_refund.profile_id IS DISTINCT FROM v_order.profile_id
       OR v_refund.status IS DISTINCT FROM 'requested'
       OR v_order.status IS DISTINCT FROM 'refund_requested'
       OR EXISTS (SELECT 1 FROM public.refunds AS r WHERE r.order_id = v_order_id AND r.id <> p_refund_id) THEN
        RAISE EXCEPTION USING ERRCODE = 'V0409', MESSAGE = '신청 상태를 확인할 수 없습니다.';
    END IF;
    IF v_refund.category NOT IN ('단순변심', '상품불량', '배송오류', '사이즈불일치', '기타')
       OR pg_catalog.length(pg_catalog.btrim(v_refund.reason)) NOT BETWEEN 1 AND 1000
       OR v_order.total_amount::text IN ('NaN', 'Infinity', '-Infinity')
       OR v_order.shipping_fee::text IN ('NaN', 'Infinity', '-Infinity')
       OR v_refund.amount::text IN ('NaN', 'Infinity', '-Infinity')
       OR v_order.total_amount < 0 OR v_order.shipping_fee < 0
       OR v_order.shipping_fee > v_order.total_amount THEN
        RAISE EXCEPTION USING ERRCODE = 'V0409', MESSAGE = '신청 금액을 확인할 수 없습니다.';
    END IF;
    v_amount := v_order.total_amount - v_order.shipping_fee;
    IF v_refund.category IN ('상품불량', '배송오류') THEN
        v_amount := v_amount + v_order.shipping_fee;
    END IF;
    IF v_refund.amount IS DISTINCT FROM v_amount THEN
        RAISE EXCEPTION USING ERRCODE = 'V0409', MESSAGE = '신청 금액이 일치하지 않습니다.';
    END IF;

    UPDATE public.refunds
    SET status = p_decision, admin_memo = v_memo, updated_at = pg_catalog.now()
    WHERE id = p_refund_id AND order_id = v_order_id
      AND profile_id = v_order.profile_id AND status = 'requested' AND amount = v_amount;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    IF v_count <> 1 THEN
        RAISE EXCEPTION USING ERRCODE = 'V0409', MESSAGE = '신청 상태가 변경되었습니다.';
    END IF;
    v_order_status := CASE WHEN p_decision = 'approved' THEN 'refunded' ELSE 'delivered' END;
    UPDATE public.orders
    SET status = v_order_status, updated_at = pg_catalog.now()
    WHERE id = v_order_id AND profile_id = v_refund.profile_id AND status = 'refund_requested';
    GET DIAGNOSTICS v_count = ROW_COUNT;
    IF v_count <> 1 THEN
        RAISE EXCEPTION USING ERRCODE = 'V0409', MESSAGE = '주문 상태가 변경되었습니다.';
    END IF;
    RETURN pg_catalog.jsonb_build_object('refund_id', p_refund_id, 'status', p_decision);
END;
$function$;

REVOKE ALL ON FUNCTION public.decide_refund(uuid, uuid, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.decide_refund(uuid, uuid, text, text) TO service_role;

DO $check$
BEGIN
    IF pg_catalog.has_function_privilege('anon', 'public.decide_refund(uuid,uuid,text,text)', 'EXECUTE')
       OR pg_catalog.has_function_privilege('authenticated', 'public.decide_refund(uuid,uuid,text,text)', 'EXECUTE')
       OR EXISTS (
           SELECT 1 FROM pg_catalog.pg_proc AS p
           CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) AS a
           WHERE p.oid = pg_catalog.to_regprocedure('public.decide_refund(uuid,uuid,text,text)')
             AND a.privilege_type = 'EXECUTE'
             AND a.grantee <> p.proowner
             AND a.grantee <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'service_role')
       ) THEN
        RAISE EXCEPTION '환불 결정 함수에 예상하지 못한 실행 권한이 있습니다.';
    END IF;
END;
$check$;
COMMIT;
