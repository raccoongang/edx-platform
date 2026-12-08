/**
 * The XBlock JavaScript runtime of an offline archive page, with no application behind it.
 *
 * A block rendered for an archive names this runtime in its data-runtime-class, and XBlock.initializeBlocks creates
 * one for it. A block's script reaches its state and its handlers only through loadState, callHandler and
 * handlerMode. Here no learner's state is known and no handler can be called, so every page is read-only.
 */
(function(XBlock) {
    'use strict';

    var Base = XBlock.Runtime.v1;

    function v1() {
        Base.call(this);
    }

    v1.prototype = Object.create(Base.prototype);
    v1.prototype.constructor = v1;

    /** Whether handlers are live, queued or unavailable ("none"). */
    v1.prototype.handlerMode = function() {
        return 'none';
    };

    /** Call a handler: none can be called. */
    v1.prototype.callHandler = function() {
        return Promise.resolve({status: 'unavailable'});
    };

    /** The learner's state, unknown (null, which is not empty), with no stored calls and no results of a replay. */
    v1.prototype.loadState = function() {
        return Promise.resolve({state: null, pending: [], results: []});
    };

    /** No handler answers at any URL: a script that asks for one fails here rather than make a request. */
    v1.prototype.handlerUrl = function() {
        throw new Error('An offline archive has no handler URLs: call handlers through runtime.callHandler.');
    };

    window.OfflineRuntime = {v1: v1};
}(window.XBlock));
